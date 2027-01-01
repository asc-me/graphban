import { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useApiKeys, useFleetTierMap, useMachines, useRemoveMachine, useRevokeSession, useSessions, useTestMachineHarness } from "@/lib/queries";
import { relTime } from "@/lib/relTime";
import { projectPath } from "@/lib/routes";
import type { ApiKey, FleetTierCell, Machine, MachineHarness, Session } from "@/lib/types";

/**
 * A report older than this is history, not current status (GRPH-1442, GRPH-2150): the machine
 * reads "last seen <date>" and a clean report reads STALE, never ✓ CLEAN.
 */
export const STALE_DAYS = 7;

/** True when `iso` parses and is older than STALE_DAYS. An unparseable time is not stale here. */
export function isStaleAt(iso: string | null | undefined, now = Date.now()): boolean {
  const t = Date.parse(iso ?? "");
  return Number.isFinite(t) && now - t > STALE_DAYS * 86400_000;
}

export function lastSeenDate(iso: string): string {
  return new Date(iso).toLocaleDateString();
}

/**
 * ONE state per machine, worded and coloured the same here and on the dashboard card:
 * ✓ CLEAN (green), × REPORTED · n FAIL (failure red), ○ NEVER REPORTED (grey) — plus
 * ? REPORTED · UNKNOWN (muted) for a report with no FAIL that was still not all-PASS.
 */
export function MachineState({ machine, staleSince }: {
  machine: Pick<Machine, "state" | "fail_count"> & { unknowns?: number } | null;
  /** The report time when it is older than STALE_DAYS: a clean report that old reads STALE. */
  staleSince?: string | null;
}) {
  if (!machine) {
    return <span data-state="never" className="font-mono text-small text-faint">○ NEVER REPORTED</span>;
  }
  if (machine.state === "failed") {
    return (
      <span data-state="failed" className="font-mono text-small text-danger">
        × REPORTED · {machine.fail_count} FAIL
      </span>
    );
  }
  if (machine.state === "unknown") {
    // No FAIL, but not all PASS either: a check that could not run is never a pass.
    return (
      <span data-state="unknown" className="font-mono text-small text-muted">
        ? REPORTED · {machine.unknowns ? `${machine.unknowns} ` : ""}UNKNOWN
      </span>
    );
  }
  if (staleSince) {
    // Clean once, too long ago to say anything about now.
    return (
      <span data-state="stale" className="font-mono text-small text-muted">
        STALE · last seen {lastSeenDate(staleSince)}
      </span>
    );
  }
  return <span data-state="clean" className="font-mono text-small text-accent">✓ CLEAN</span>;
}

export function isStale(m: Machine, now = Date.now()): boolean {
  return isStaleAt(m.last_reported_at, now);
}

/** The display name of a sign-in: the machine it named (its current label where one
 *  reported), else the label captured at sign-in, else the kind. */
export function sessionName(s: Session): string {
  return s.machine || s.label || (s.kind === "cli" ? "CLI" : "Browser");
}

function SessionState({ session }: { session: Session }) {
  if (session.state === "revoked") {
    return <span data-state="revoked" className="font-mono text-small text-faint">SIGNED OUT</span>;
  }
  if (session.state === "expired") {
    // Idle past the refresh lifetime — not signed out, and not active either.
    return <span data-state="expired" className="font-mono text-small text-muted">EXPIRED · IDLE</span>;
  }
  if (session.state === "max_age") {
    return <span data-state="max_age" className="font-mono text-small text-muted">ENDED · MAXIMUM AGE</span>;
  }
  return <span data-state="active" className="font-mono text-small text-accent">✓ ACTIVE</span>;
}

/** A browser sign-in this close to its end date is marked for attention (GRPH-3584). */
export const ENDING_SOON_DAYS = 14;

/** The Ends cell. A browser sign-in that owns live keys says they end with it (GRPH-3498). */
function SessionEnds({ session }: { session: Session }) {
  if (!session.ends_at) return <>—</>;
  const date = new Date(session.ends_at).toLocaleDateString();
  const n = session.live_keys;
  if (session.kind !== "browser" || session.state !== "active" || n === 0) return <>{date}</>;
  const soon = Date.parse(session.ends_at) - Date.now() < ENDING_SOON_DAYS * 86400_000;
  return (
    <>
      {n} {n === 1 ? "key ends" : "keys end"} with it on {date}
      {soon ? (
        <span className="mt-1 block max-w-xs text-[12px] text-danger">
          <strong>Needs attention: ends within {ENDING_SOON_DAYS} days.</strong> Sign in again and run{" "}
          <code className="font-mono">gban setup</code> on that machine for a new key.
        </span>
      ) : null}
    </>
  );
}

/** How many keys signing out a session revokes: every UNREVOKED key it owns, expired
 *  ones included — the server's `revoke_keys_of_session` marks those too, so the live
 *  count alone would understate the act. Mirrors that filter (owner session-or-unrecorded,
 *  matched on session_id or owner_id) over the caller's full key list. */
export function keysSignOutRevokes(keys: readonly ApiKey[], sessionId: string): number {
  return keys.filter((k) =>
    !k.revoked
    && (k.owner_kind === "session" || k.owner_kind == null)
    && (k.session_id === sessionId || k.owner_id === sessionId)).length;
}

/** Sign out with the count stated BEFORE it runs (GRPH-2724). `revokeCount` is null when
 *  the key list could not be loaded — an unknown count says so, never reads as zero.
 *  While the list is still loading the confirm waits, rather than calling the count unknown. */
export function SignOutSessionDialog({ session, revokeCount, countPending = false, onClose }: {
  session: Session; revokeCount: number | null; countPending?: boolean; onClose: () => void;
}) {
  const revoke = useRevokeSession();
  const name = sessionName(session);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div role="dialog" aria-modal="true" aria-label={`Sign out ${name}?`}
           className="w-full max-w-md rounded-[14px] border border-line-2 bg-surface p-4">
        <div className="mb-2 text-lead font-semibold">Sign out “{name}”?</div>
        <p className="text-[13px] text-fg-2" data-testid="sign-out-count">
          {countPending
            ? "Counting the keys this session owns…"
            : revokeCount === null
              ? "The key list could not be loaded, so how many keys this revokes is unknown. Every unrevoked key this session owns stops working."
              : revokeCount === 0
                ? "This session owns no unrevoked keys — 0 keys will be revoked. The sign-in itself ends."
                : `This revokes ${revokeCount} ${revokeCount === 1 ? "key" : "keys"} it owns — every agent on them stops on its next call.`}
        </p>
        <p className="mt-1 text-[12px] text-muted">
          The sign-in cannot renew afterwards; that machine signs in again with <code className="font-mono">gban login</code>.
        </p>
        {revoke.isError ? (
          <p role="alert" className="mt-2 text-[12px] text-danger">
            Could not sign out: {errorDetail(revoke.error, "request failed")}
          </p>
        ) : null}
        <div className="mt-3 flex justify-end gap-2">
          <Button variant="ghost" size="sm" onClick={onClose}>Cancel</Button>
          <Button
            variant="danger" size="sm" disabled={revoke.isPending || countPending}
            onClick={() => revoke.mutate(session.id, { onSuccess: onClose })}
          >
            Sign out
          </Button>
        </div>
      </div>
    </div>
  );
}

/** The caller's sign-ins (GRPH-P137 Sessions): one row per `gban login` / browser sign-in,
 *  with the machine, kind, last activity (key use included), live keys under it, and a
 *  Sign out that revokes exactly that session — after stating how many keys that takes. */
export function SessionsSection() {
  const q = useSessions();
  const keysQ = useApiKeys();
  const [signOut, setSignOut] = useState<Session | null>(null);
  const rows = q.data ?? [];
  return (
    <div className="space-y-3" data-testid="sessions-section">
      <div>
        <h2 className="text-lead font-semibold">Sessions</h2>
        <p className="mt-0.5 text-[13px] text-muted">
          Every sign-in — <code>gban login</code> and browser. Sign out revokes one session;
          a key it owns keeps the session alive while it is used.
        </p>
      </div>
      {q.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not load sessions: {errorDetail(q.error, "request failed")}</p>
      ) : q.isPending ? (
        <p className="text-[13px] text-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-[13px] text-muted" data-testid="sessions-empty">
          No sign-ins recorded yet — sessions appear here from the first <code>gban login</code> or
          browser sign-in on this version.
        </p>
      ) : (
        <table className="w-full text-left text-[13px]">
          <thead className="font-mono text-[10px] uppercase tracking-wide text-faint">
            <tr>
              <th className="py-1.5 pr-3">Session</th>
              <th className="pr-3">Kind</th>
              <th className="pr-3">Last active</th>
              <th className="pr-3">Live keys</th>
              <th className="pr-3">Ends</th>
              <th className="pr-3">State</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.id} className="border-t border-line" data-testid="session-row">
                <td className="py-2 pr-3 font-semibold">
                  {sessionName(s)}
                  {s.current ? <span className="ml-1.5 font-normal text-faint">(this device)</span> : null}
                </td>
                <td className="pr-3 font-mono text-[12px]">{s.kind}</td>
                <td className="pr-3 text-fg-2">{relTime(s.last_activity_at) ?? "—"}</td>
                <td className="pr-3 font-mono text-[12px]">{s.live_keys}</td>
                <td className="pr-3 text-fg-2" data-testid="session-ends">
                  <SessionEnds session={s} />
                </td>
                <td className="pr-3"><SessionState session={s} /></td>
                <td className="text-right">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={s.state !== "active"}
                    aria-label={`Sign out ${sessionName(s)}`}
                    onClick={() => setSignOut(s)}
                  >
                    Sign out
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {signOut ? (
        <SignOutSessionDialog
          session={signOut}
          revokeCount={keysQ.data ? keysSignOutRevokes(keysQ.data, signOut.id) : null}
          countPending={keysQ.isPending}
          onClose={() => setSignOut(null)}
        />
      ) : null}
    </div>
  );
}


/**
 * A row with no report time has never reported. The machines API leaves those out;
 * a blank here is the same fact and must not become a card (GRPH-2766).
 */
export function hasReported(m: { last_reported_at?: string | null }): boolean {
  return Boolean(m.last_reported_at);
}

/** What a person runs on the machine for a new scan. This box only stores the last report. */
export const RESCAN_COMMAND = "gban harness list --rescan";

const TEST_STATE_LABEL: Record<string, string> = {
  available: "available",
  not_signed_in: "signed out",
  not_tested: "not tested",
  error: "error",
  not_installed: "not installed",
};

export type TierRead = "no-project" | "loading" | "error" | "unserved" | "ready";

/** A tier-map cell reduced to the facts this page joins. The model is not a pick. */
export interface TierFact {
  harness: string;
  tier: string;
  model?: string;
}

export interface TierGap {
  tier: string;
  /** "unserved" is the red warning; "untested" is a muted note naming the test command. */
  kind: "unserved" | "untested";
  /** untested only: an installed harness whose test would settle the tier. */
  harness?: string;
}

/** Installed is the roster flag, not the AI-provider `state` (`not_offered` is still installed). */
export function isInstalledHarness(h: MachineHarness): boolean {
  return h.installed !== false && h.test_state !== "not_installed";
}

/**
 * Signed in, for a tier warning: installed, last test `available`, and that test is still
 * inside the day the box calls current (GRPH-2761). A day-old `available` stays on the row
 * and does not count. There is no second resolver — `Matrix.resolve`'s winner is not on
 * this payload (GRPH-2773).
 */
export function isSignedIn(h: MachineHarness | undefined): boolean {
  return !!h
    && isInstalledHarness(h)
    && h.test_state === "available"
    && h.freshness === "current";
}

/**
 * Installed but never tested: no dated test result (`available`/`not_signed_in`/`error`).
 * Its signed-in state is unknown, not signed out (GRPH-2784).
 */
export function isUntestedHarness(h: MachineHarness): boolean {
  return isInstalledHarness(h)
    && h.test_state !== "available"
    && h.test_state !== "not_signed_in"
    && h.test_state !== "error";
}

export function harnessTitle(h: MachineHarness): string {
  return h.display_name || h.label || h.name;
}

export function harnessStateLabel(h: MachineHarness): string {
  const base = TEST_STATE_LABEL[h.test_state ?? ""] ?? (isInstalledHarness(h) ? "not tested" : "not installed");
  if (isInstalledHarness(h) && h.freshness === "not_tested_recently") return `${base} · not tested recently`;
  return base;
}

/**
 * The tiers the catalog lists this harness for, in the order the tier map sent them.
 * "cheap · frontier · s", not one cell's model. Empty means this project lists it for none.
 */
export function tiersListedFor(name: string, cells: TierFact[]): string {
  const seen = new Set<string>();
  const tiers: string[] = [];
  for (const cell of cells) {
    if (cell.harness !== name || !cell.tier || seen.has(cell.tier)) continue;
    seen.add(cell.tier);
    // `tier · harness:model`; an empty model is the tier alone, never a trailing colon.
    tiers.push(cell.model ? `${cell.tier} · ${name}:${cell.model}` : cell.tier);
  }
  return tiers.join(", ");
}

/**
 * One gap per tier no harness on this machine is known to serve.
 *
 * A tier is the set of harnesses the catalog lists for it. The machine serves it when any
 * one of those is installed and signed in. Walking each cell as "the tier names this
 * harness" warns for every other catalog harness, including on a machine that has one
 * that would actually run (GRPH-2773).
 *
 * Of the rest, "unserved" needs none of the listed harnesses installed, or every installed
 * one with a known signed-out or failed test. A tier with an installed but never-tested
 * harness is "untested": unknown is not "cannot serve" (GRPH-2784).
 */
export function tierGaps(rows: MachineHarness[] | undefined, cells: TierFact[]): TierGap[] {
  const byName = new Map((rows ?? []).map((h) => [h.name, h]));
  const harnessesByTier = new Map<string, string[]>();
  const tierOrder: string[] = [];
  for (const cell of cells) {
    if (!cell.harness || !cell.tier) continue;
    let listed = harnessesByTier.get(cell.tier);
    if (!listed) {
      listed = [];
      harnessesByTier.set(cell.tier, listed);
      tierOrder.push(cell.tier);
    }
    if (!listed.includes(cell.harness)) listed.push(cell.harness);
  }
  const out: TierGap[] = [];
  for (const tier of tierOrder) {
    const listed = (harnessesByTier.get(tier) ?? []).map((name) => byName.get(name));
    if (listed.some(isSignedIn)) continue;
    const untested = listed.filter((h): h is MachineHarness => !!h && isUntestedHarness(h));
    if (untested.length > 0) {
      out.push({ tier, kind: "untested", harness: untested[0].name });
    } else {
      out.push({ tier, kind: "unserved" });
    }
  }
  return out;
}

export function warningText(w: { tier: string }): string {
  return `nothing here can serve ${w.tier}`;
}

function tierFacts(cells: FleetTierCell[] | undefined): TierFact[] {
  return (cells ?? []).map((c) => ({ harness: c.harness, tier: c.tier, model: c.effective_model }));
}

function TierMapNote({ read }: { read: TierRead }) {
  if (read === "ready") return null;
  if (read === "no-project") {
    return (
      <p className="text-[13px] text-muted" data-testid="tier-map-status">
        Open a project to see which tiers each harness is listed for.
      </p>
    );
  }
  if (read === "loading") {
    return <p className="text-[13px] text-muted" data-testid="tier-map-status">Loading this project’s tier map…</p>;
  }
  if (read === "error") {
    return (
      <p role="alert" className="text-[13px] text-danger" data-testid="tier-map-status">
        Could not read this project’s tier map. A tier this machine cannot serve would not show here.
      </p>
    );
  }
  return (
    <p className="text-[13px] text-muted" data-testid="tier-map-status">
      This project’s tier map has not been served, so a tier this machine cannot serve would not show here.
    </p>
  );
}

function HarnessMark({ title, name }: { title: string; name: string }) {
  const letter = Array.from(title)[0]?.toUpperCase() || "?";
  return (
    <span
      aria-hidden
      data-testid={`harness-icon-${name}`}
      className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-surface-3 font-mono text-[12px] text-fg"
    >
      {letter}
    </span>
  );
}

/** What one in-flight or just-finished web Test has to say before the list refetches. */
interface LiveNote {
  error: string;
  reply: string;
  testedAt: string | null;
}

function HarnessRow({
  h, cells, read, bridge, busy, elapsed, notice, shownReply, shownAt, onTest,
}: {
  h: MachineHarness;
  cells: TierFact[];
  read: TierRead;
  /** The box can call this machine's bridge. False replaces the button with the command. */
  bridge: boolean;
  busy: boolean;
  elapsed: number;
  notice: string;
  shownReply: string;
  shownAt: string | null | undefined;
  onTest: () => void;
}) {
  const installed = isInstalledHarness(h);
  const title = harnessTitle(h);
  const stale = installed && h.freshness === "not_tested_recently";
  const tiers = read === "ready" ? tiersListedFor(h.name, cells) : "";
  const when = shownAt ? relTime(shownAt) : null;
  const failedTest = installed && (h.test_state === "error" || h.test_state === "not_signed_in");
  const failureDetail = failedTest && !notice ? (h.detail ?? "").trim() : "";
  const lastGood = failedTest && h.last_available_at ? relTime(h.last_available_at) : null;
  return (
    <li
      data-testid={`harness-${h.name}`}
      data-installed={installed ? "true" : "false"}
      data-freshness={h.freshness ?? ""}
      data-bridge={installed ? (bridge ? "up" : "down") : ""}
      className={`flex flex-wrap items-center gap-2 py-1.5 ${stale ? "text-muted" : ""}`}
    >
      <HarnessMark title={title} name={h.name} />
      <span className="font-medium text-fg">{title}</span>
      {h.vendor ? <span className="text-fg-2">{h.vendor}</span> : null}
      <span className="font-mono text-[12px] text-fg-2">{h.version || "—"}</span>
      <span className="font-mono text-small uppercase tracking-wide text-muted">{harnessStateLabel(h)}</span>
      {read === "ready" ? (
        <span data-testid={`served-tier-${h.name}`} className="font-mono text-[12px] text-fg-2">
          {tiers || "serves no tier on this project"}
        </span>
      ) : null}
      {installed && bridge ? (
        <>
          <Button type="button" variant="outline" size="sm" aria-label={`Test ${h.name}`} disabled={busy} onClick={() => { void onTest(); }}>
            Test
          </Button>
          {busy ? (
            <span data-testid={`testing-${h.name}`} className="font-mono text-[12px] text-muted">
              Testing… {elapsed}s
            </span>
          ) : null}
        </>
      ) : installed ? (
        <code data-testid={`test-command-${h.name}`} className="font-mono text-[12px] text-fg-2">
          gban harness test {h.name}
        </code>
      ) : h.install ? (
        <code className="font-mono text-[12px] text-fg-2">{h.install}</code>
      ) : (
        <span className="text-[12px] text-muted">No install command in this report.</span>
      )}
      {shownReply || when ? (
        <span data-testid={`test-result-${h.name}`} className="basis-full pl-9 text-[12px] text-fg-2">
          {shownReply ? <span>{shownReply}</span> : null}
          {when ? <span> tested {when}</span> : null}
        </span>
      ) : null}
      {notice ? (
        <span role="alert" data-testid={`test-error-${h.name}`} className="basis-full pl-9 text-[12px] text-danger">
          {notice}
        </span>
      ) : null}
      {failureDetail ? (
        <span data-testid={`test-detail-${h.name}`} className="basis-full pl-9 text-[12px] text-danger">
          Last report said: {failureDetail}
        </span>
      ) : null}
      {lastGood ? (
        <span data-testid={`last-available-${h.name}`} className="basis-full pl-9 text-[12px] text-muted">
          last available {lastGood}
        </span>
      ) : null}
      {installed && h.test_state === "not_signed_in" && h.sign_in ? (
        <span className="basis-full pl-9 text-[12px] text-muted">
          Sign in with <code className="font-mono text-fg-2">{h.sign_in}</code>
        </span>
      ) : null}
    </li>
  );
}

function MachineHarnesses({
  machine, cells, read, onRescan, rescanning, rescanned, bridge, pending, live, now, onTest,
}: {
  machine: Machine;
  cells: TierFact[];
  read: TierRead;
  onRescan: () => void;
  rescanning: boolean;
  rescanned: boolean;
  bridge: boolean;
  pending: Record<string, number>;
  live: Record<string, LiveNote>;
  now: number;
  onTest: (name: string) => void;
}) {
  const rows = machine.harness_states;
  const name = machine.label || machine.machine_id;
  if (!rows) {
    return (
      <div className="mt-3 border-t border-line pt-3" data-testid="machine-harnesses">
        <p className="text-[13px] text-muted" data-testid="harnesses-unknown">
          This report did not include a harness list.
        </p>
        <Rescan name={name} onRescan={onRescan} rescanning={rescanning} rescanned={rescanned} />
      </div>
    );
  }
  const installed = rows.filter(isInstalledHarness);
  const missing = rows.filter((h) => !isInstalledHarness(h));
  const gaps = read === "ready" ? tierGaps(rows, cells) : [];
  const warnings = gaps.filter((g) => g.kind === "unserved");
  const untested = gaps.filter((g) => g.kind === "untested");
  return (
    <div className="mt-3 border-t border-line pt-3" data-testid="machine-harnesses">
      {warnings.length > 0 ? (
        <ul className="mb-2 space-y-1" data-testid="tier-warnings">
          {warnings.map((w) => (
            <li key={w.tier} role="status" data-testid="tier-warning" className="text-[13px] text-danger">
              {warningText(w)}
            </li>
          ))}
        </ul>
      ) : null}
      {untested.length > 0 ? (
        <ul className="mb-2 space-y-1" data-testid="tier-untested-notes">
          {untested.map((g) => (
            <li key={g.tier} role="status" data-testid="tier-untested" className="text-[13px] text-muted">
              {g.tier}: not tested yet — <code className="font-mono text-fg-2">gban harness test {g.harness}</code>
            </li>
          ))}
        </ul>
      ) : null}
      <h3 className="font-mono text-[10px] uppercase tracking-wide text-faint">
        Installed harnesses ({installed.length})
      </h3>
      {installed.length === 0 ? (
        <p className="py-1 text-[13px] text-muted">None installed.</p>
      ) : (
        <ul data-testid="harnesses-installed">
          {installed.map((h) => {
            const key = `${machine.id}:${h.name}`;
            const started = pending[key];
            const note = live[key];
            return (
              <HarnessRow
                key={h.name}
                h={h}
                cells={cells}
                read={read}
                bridge={bridge}
                busy={started != null}
                elapsed={started == null ? 0 : Math.max(0, Math.floor((now - started) / 1000))}
                notice={note?.error ?? ""}
                shownReply={note?.reply || h.reply || ""}
                shownAt={note?.testedAt || h.tested_at}
                onTest={() => onTest(h.name)}
              />
            );
          })}
        </ul>
      )}
      <details className="mt-2" data-testid="harnesses-not-installed">
        <summary className="cursor-pointer font-mono text-[10px] uppercase tracking-wide text-faint">
          Not installed ({missing.length})
        </summary>
        {missing.length === 0 ? (
          <p className="py-1 text-[13px] text-muted">Every reported harness is installed.</p>
        ) : (
          <ul>
            {missing.map((h) => (
              <HarnessRow
                key={h.name}
                h={h}
                cells={cells}
                read={read}
                bridge={false}
                busy={false}
                elapsed={0}
                notice=""
                shownReply={h.reply || ""}
                shownAt={h.tested_at}
                onTest={() => {}}
              />
            ))}
          </ul>
        )}
      </details>
      <Rescan name={name} onRescan={onRescan} rescanning={rescanning} rescanned={rescanned} />
    </div>
  );
}

function Rescan({
  name, onRescan, rescanning, rescanned,
}: { name: string; onRescan: () => void; rescanning: boolean; rescanned: boolean }) {
  return (
    <div className="mt-2">
      <Button type="button" variant="ghost" size="sm" aria-label={`Rescan ${name}`} disabled={rescanning} onClick={onRescan}>
        Rescan
      </Button>
      {rescanned ? (
        <p className="mt-1 text-[13px] text-muted" data-testid="rescan-note">
          Refreshed the stored report. Run <code className="font-mono text-fg-2">{RESCAN_COMMAND}</code> on this machine for a new scan.
        </p>
      ) : null}
    </div>
  );
}

export function MachinesPanel() {
  const { active, activeId } = useProjectCtx();
  const q = useMachines();
  const remove = useRemoveMachine();
  const test = useTestMachineHarness();
  const tierMap = useFleetTierMap(activeId || undefined);
  const [rescanned, setRescanned] = useState<Record<string, boolean>>({});
  const [rescanning, setRescanning] = useState<string | null>(null);
  const [pending, setPending] = useState<Record<string, number>>({});
  const [live, setLive] = useState<Record<string, LiveNote>>({});
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (Object.keys(pending).length === 0) return;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [pending]);

  async function runTest(machineId: string, name: string) {
    const key = `${machineId}:${name}`;
    // A second click joins the one already running: the button is disabled, and this
    // returns without a second request. The bridge does the same if two callers arrive.
    if (pending[key]) return;
    setPending((prev) => ({ ...prev, [key]: Date.now() }));
    setLive((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
    try {
      const result = await test.mutateAsync({ id: machineId, name });
      setLive((prev) => ({
        ...prev,
        [key]: result.reachable && result.state !== "available"
          ? { error: result.detail || result.reply || `the test ended ${result.state || "in error"}`, reply: "", testedAt: result.tested_at }
          : result.reachable
          ? { error: "", reply: result.reply || result.detail, testedAt: result.tested_at }
          : { error: result.detail || "the harness bridge refused the connection", reply: "", testedAt: null },
      }));
    } catch (err) {
      setLive((prev) => ({
        ...prev,
        [key]: { error: errorDetail(err, "the test could not be sent"), reply: "", testedAt: null },
      }));
    } finally {
      setPending((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  }
  const rows = (q.data ?? []).filter(hasReported);
  const read: TierRead = !activeId
    ? "no-project"
    : tierMap.isError
      ? "error"
      : tierMap.isPending
        ? "loading"
        : (tierMap.data?.cells.length ?? 0) === 0
          ? "unserved"
          : "ready";
  const cells = read === "ready" ? tierFacts(tierMap.data?.cells) : [];
  const tierHref = active?.tag ? projectPath(active.tag, "fleet") : "/fleet";

  async function rescan(id: string) {
    setRescanning(id);
    const result = await q.refetch();
    setRescanning(null);
    // GET /api/machines re-reads what the box already stored. Success is not a reachability
    // check, and it is not "can't be reached" — that sentence was a refetch wearing a failure.
    if (!result.isError) setRescanned((prev) => ({ ...prev, [id]: true }));
  }

  return (
    <div className="space-y-4 p-5" data-testid="machines-panel">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h2 className="text-lead font-semibold">Machines</h2>
          <p className="mt-0.5 text-[13px] text-muted">
            Computers that ran <code>gban setup</code> or <code>gban doctor</code> and reported. A clean report
            is what turns “Connect your agent” ✓.
          </p>
        </div>
        <Link to={tierHref} className="text-[13px] text-muted underline">Tier map</Link>
      </div>
      {q.isError ? (
        <p role="alert" data-testid="machines-load-error" className="text-[13px] text-danger">Could not load machines: {errorDetail(q.error, "request failed")}</p>
      ) : q.isPending ? (
        <p className="text-[13px] text-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-[13px] text-muted" data-testid="machines-empty">
          <span className="font-mono text-small text-faint">○ NEVER REPORTED</span>
          {" — no machine has reported yet. Run "}
          <code>gban setup</code>
          {" or "}
          <code>gban doctor</code>
          {" on a dev machine and it appears here."}
        </p>
      ) : (
        <div className="space-y-3">
          <TierMapNote read={read} />
          {rows.map((m) => {
            const stale = isStale(m);
            const name = m.label || m.machine_id;
            return (
              <article key={m.id} className="rounded-md border border-line px-4 py-3" data-testid="machine-row">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <h3 className="text-lead font-semibold">{name}</h3>
                    <p className="mt-0.5 text-[13px] text-fg-2">
                      <span>{m.os || "—"}</span>
                      <span className="px-1.5 text-faint">·</span>
                      <span className="font-mono text-[12px]">gban {m.gban_version || "—"}</span>
                      <span className="px-1.5 text-faint">·</span>
                      <span className="font-mono text-[12px]">gbfleet {m.gbfleet_version || "—"}</span>
                      <span className="px-1.5 text-faint">·</span>
                      <span>
                        {stale ? `last seen ${lastSeenDate(m.last_reported_at)}` : relTime(m.last_reported_at) ?? "—"}
                      </span>
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <MachineState machine={m} staleSince={stale ? m.last_reported_at : null} />
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={remove.isPending}
                      aria-label={`Remove ${name}`}
                      onClick={() => remove.mutate(m.id)}
                    >
                      Remove
                    </Button>
                  </div>
                </div>
                {m.bridge_reachable !== true ? (
                  <p data-testid="bridge-down" className="mt-2 text-[13px] text-muted">
                    The harness bridge isn&apos;t running on this machine, so Test runs there, not from here. Run the command on a row, or start the bridge with <code className="font-mono text-fg-2">gban harness install</code>.
                  </p>
                ) : null}
                <MachineHarnesses
                  machine={m}
                  cells={cells}
                  read={read}
                  rescanning={rescanning === m.id}
                  rescanned={!!rescanned[m.id]}
                  onRescan={() => { void rescan(m.id); }}
                  bridge={m.bridge_reachable === true}
                  pending={pending}
                  live={live}
                  now={now}
                  onTest={(name) => { void runTest(m.id, name); }}
                />
              </article>
            );
          })}
        </div>
      )}
      {remove.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not remove: {errorDetail(remove.error, "request failed")}</p>
      ) : null}
      <SessionsSection />
    </div>
  );
}

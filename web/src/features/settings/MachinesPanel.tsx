import { Button } from "@/components/ui/button";
import { errorDetail } from "@/lib/errors";
import { useMachines, useRemoveMachine, useRevokeSession, useSessions } from "@/lib/queries";
import { relTime } from "@/lib/relTime";
import type { Machine, Session } from "@/lib/types";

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
  return <span data-state="active" className="font-mono text-small text-accent">✓ ACTIVE</span>;
}

/** The caller's sign-ins (GRPH-P137 Sessions): one row per `gban login` / browser sign-in,
 *  with the machine, kind, last activity (key use included), live keys under it, and a
 *  Sign out that revokes exactly that session. */
export function SessionsSection() {
  const q = useSessions();
  const revoke = useRevokeSession();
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
                <td className="pr-3"><SessionState session={s} /></td>
                <td className="text-right">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={s.state !== "active" || revoke.isPending}
                    aria-label={`Sign out ${sessionName(s)}`}
                    onClick={() => revoke.mutate(s.id)}
                  >
                    Sign out
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {revoke.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not sign out: {errorDetail(revoke.error, "request failed")}</p>
      ) : null}
    </div>
  );
}

export function MachinesPanel() {
  const q = useMachines();
  const remove = useRemoveMachine();
  const rows = q.data ?? [];
  return (
    <div className="space-y-4 p-5" data-testid="machines-panel">
      <div>
        <h2 className="text-lead font-semibold">Machines</h2>
        <p className="mt-0.5 text-[13px] text-muted">
          Computers that ran <code>gban setup</code> or <code>gban doctor</code> and reported. A clean report
          is what turns “Connect your agent” ✓.
        </p>
      </div>
      {q.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not load machines: {errorDetail(q.error, "request failed")}</p>
      ) : q.isPending ? (
        <p className="text-[13px] text-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-[13px] text-muted" data-testid="machines-empty">
          <span className="font-mono text-small text-faint">○ NEVER REPORTED</span> — run{" "}
          <code>gban doctor</code> on a dev machine and it appears here.
        </p>
      ) : (
        <table className="w-full text-left text-[13px]">
          <thead className="font-mono text-[10px] uppercase tracking-wide text-faint">
            <tr>
              <th className="py-1.5 pr-3">Machine</th>
              <th className="pr-3">OS</th>
              <th className="pr-3">gban</th>
              <th className="pr-3">gbfleet</th>
              <th className="pr-3">Harnesses</th>
              <th className="pr-3">Last report</th>
              <th className="pr-3">State</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {rows.map((m) => (
              <tr key={m.id} className="border-t border-line" data-testid="machine-row">
                <td className="py-2 pr-3 font-semibold">{m.label || m.machine_id}</td>
                <td className="pr-3 text-fg-2">{m.os || "—"}</td>
                <td className="pr-3 font-mono text-[12px]">{m.gban_version || "—"}</td>
                <td className="pr-3 font-mono text-[12px]">{m.gbfleet_version || "—"}</td>
                <td className="pr-3 text-fg-2">{m.harnesses.join(", ") || "—"}</td>
                <td className="pr-3 text-fg-2">
                  {isStale(m)
                    ? `last seen ${lastSeenDate(m.last_reported_at)}`
                    : relTime(m.last_reported_at) ?? "—"}
                </td>
                <td className="pr-3"><MachineState machine={m} staleSince={isStale(m) ? m.last_reported_at : null} /></td>
                <td className="text-right">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={remove.isPending}
                    aria-label={`Remove ${m.label || m.machine_id}`}
                    onClick={() => remove.mutate(m.id)}
                  >
                    Remove
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {remove.isError ? (
        <p role="alert" className="text-[13px] text-danger">Could not remove: {errorDetail(remove.error, "request failed")}</p>
      ) : null}
      <SessionsSection />
    </div>
  );
}

/**
 * This box → Registration (GRPH-2110, GRPH-P109 "Failure modes").
 *
 * Every account made on this box is registered with Ascme Labs through an outbox the box
 * drains in the background, so sign-up never waits on the network. When the intake is down
 * or the box is offline, rows stay pending and are retried with a backoff capped at once a
 * day. This panel is the only place that shows it: the count pending, the last error, and the
 * rows the intake refused (a 4xx other than 429 — never retried).
 *
 * A failed FETCH is `PlannerError`, never "0 pending": an unknown backlog must not read as an
 * empty one.
 */
import * as React from "react";

import { CardGridSkeleton, PlannerError } from "@/components/planner/PlannerStates";
import { BoxAdminOnly, isBoxAdminRefusal } from "@/features/settings/BoxAdminOnly";
import type { RegistrationStatus } from "@/lib/api";
import { cn } from "@/lib/cn";
import { useRegistrationStatus } from "@/lib/queries";

const EVENT_LABEL: Record<string, string> = {
  registration: "Registration",
  updates_opt_in: "Product updates: opt in",
  updates_opt_out: "Product updates: opt out",
};

function Card({ children, className }: { children: React.ReactNode; className?: string }) {
  return (
    <div className={cn("rounded-[13px] border border-line-2 bg-surface-2 p-4", className)}>
      {children}
    </div>
  );
}

function Stat({ label, value, tone }: { label: string; value: number; tone?: "warn" | "bad" }) {
  return (
    <div>
      <div className="font-mono text-[10px] uppercase tracking-wide text-faint">{label}</div>
      <div
        className={cn(
          "mt-1 text-title font-semibold tabular-nums",
          tone === "warn" && value > 0 && "text-st-review",
          tone === "bad" && value > 0 && "text-st-blocked",
        )}
      >
        {value}
      </div>
    </div>
  );
}

function when(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export function RegistrationStatusView({ status }: { status: RegistrationStatus }) {
  const { pending, sent, failed_count, last_error, last_error_attempts, next_attempt_at, failed } = status;
  return (
    <div className="flex flex-col gap-4">
      <Card>
        <div className="grid grid-cols-3 gap-4">
          <Stat label="Pending" value={pending} tone="warn" />
          <Stat label="Sent" value={sent} />
          <Stat label="Refused" value={failed_count} tone="bad" />
        </div>
        {pending > 0 && last_error ? (
          <div className="mt-4 border-t border-line pt-3" data-testid="registration-last-error">
            <div className="font-mono text-[10px] uppercase tracking-wide text-faint">Last error</div>
            <p className="mt-1 break-words font-mono text-[12px] text-fg-2">{last_error}</p>
            <p className="mt-1 text-body text-muted">
              {last_error_attempts} attempt{last_error_attempts === 1 ? "" : "s"} so far.
              {next_attempt_at ? ` Next try ${when(next_attempt_at)}.` : ""} Retries back off to
              at most once a day; nothing is dropped.
            </p>
          </div>
        ) : pending > 0 ? (
          <p className="mt-4 border-t border-line pt-3 text-body text-muted">
            Queued; not attempted yet.
          </p>
        ) : null}
      </Card>
      {failed.length > 0 && (
        <Card>
          <div className="font-mono text-[10px] uppercase tracking-wide text-faint">
            Refused by the intake — not retried
          </div>
          <ul className="mt-2 flex flex-col gap-2">
            {failed.map((f) => (
              <li key={f.id} className="text-body">
                <span className="text-fg-2">{EVENT_LABEL[f.event] ?? f.event}</span>
                <span className="text-muted"> · {f.date}</span>
                <div className="break-words font-mono text-[12px] text-muted">{f.reason}</div>
              </li>
            ))}
          </ul>
          {failed_count > failed.length && (
            <p className="mt-2 text-body text-muted">
              Showing the newest {failed.length} of {failed_count}.
            </p>
          )}
        </Card>
      )}
    </div>
  );
}

export function RegistrationStatusPanel() {
  const q = useRegistrationStatus();
  if (isBoxAdminRefusal(q.error)) return <BoxAdminOnly />;
  return (
    <div className="max-w-2xl">
      <h2 className="text-[15px] font-semibold">Registration</h2>
      <p className="mb-4 mt-1 text-body text-muted">
        Each account made on this box is registered with Ascme Labs (name, email, sign-up date,
        this box&apos;s identifier). Delivery runs in the background — sign-up never waits on it.
      </p>
      {q.isPending ? (
        <CardGridSkeleton />
      ) : q.isError || !q.data ? (
        <PlannerError title="Registration status unavailable" onRetry={() => void q.refetch()} />
      ) : (
        <RegistrationStatusView status={q.data} />
      )}
    </div>
  );
}

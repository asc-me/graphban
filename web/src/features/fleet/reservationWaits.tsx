/**
 * Time items waited because a reservation held their cluster (GRPH-2612).
 *
 * An absent summary is "not measured". A measured summary with nothing in it is
 * "nothing waited". Those are different, and the page says which.
 */

export interface ReservationWaitItem {
  item: string;
  seconds: number;
  holder: string;
  reserved: string;
  seated: boolean;
}

export interface ReservationWaitPath {
  path: string;
  waits: number;
  seconds: number;
}

export interface ReservationWaitsSummary {
  measured?: boolean;
  total_seconds?: number | null;
  items?: ReservationWaitItem[];
  paths?: ReservationWaitPath[];
}

export interface ReservationWaitDrain {
  name?: string;
  reservation_waits?: ReservationWaitsSummary | null;
}

function waited(seconds: number): string {
  const rounded = Math.round(seconds * 1000) / 1000;
  return `${rounded}s`;
}

function WaitBlock({ name, summary }: { name?: string; summary?: ReservationWaitsSummary | null }) {
  const measured = summary?.measured === true;
  const items = summary?.items ?? [];
  const paths = summary?.paths ?? [];
  return (
    <div className="rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5">
      {name && <div className="mb-1 font-mono text-small text-faint">{name}</div>}
      {!measured && (
        <p className="text-body text-muted">Reservation waits have not been measured.</p>
      )}
      {measured && items.length === 0 && paths.length === 0 && (
        <p className="text-body text-muted">Measured. Nothing waited on a reservation.</p>
      )}
      {measured && (items.length > 0 || paths.length > 0) && (
        <div className="space-y-1.5">
          <p className="text-body">
            Total {waited(summary?.total_seconds ?? 0)}
          </p>
          {items.map((row) => (
            <p key={`${row.item}-${row.seated}`} className="font-mono text-small text-fg-2">
              {row.item} waited {waited(row.seconds)} on {row.reserved || "a reservation"}
              {row.holder ? ` (held by ${row.holder})` : ""}
              {" · "}
              {row.seated ? "seated" : "still waiting"}
            </p>
          ))}
          {paths.length > 0 && (
            <div>
              <p className="mt-1 text-small text-muted">paths waited on most often</p>
              {paths.map((row) => (
                <p key={row.path} className="font-mono text-small text-fg-2">
                  {row.path} — {row.waits} {row.waits === 1 ? "wait" : "waits"}, {waited(row.seconds)}
                </p>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function ReservationWaits({ drains }: { drains?: ReservationWaitDrain[] | null }) {
  const rows = drains && drains.length > 0 ? drains : [{ reservation_waits: null }];
  return (
    <section className="mb-7" data-testid="reservation-waits">
      <h2 className="text-lead font-semibold tracking-tight">Reservation waits</h2>
      <p className="mb-3 mt-0.5 text-[12px] text-muted">
        Time items waited because a reservation held their cluster, and the paths they waited on.
      </p>
      <div className="space-y-2">
        {rows.map((drain, i) => (
          <WaitBlock
            key={drain.name || i}
            name={rows.length > 1 ? drain.name : undefined}
            summary={drain.reservation_waits}
          />
        ))}
      </div>
    </section>
  );
}

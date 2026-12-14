/**
 * The import report (GRPH-1951, P92 D3). Unread sources first, then findings grouped by stage and
 * bucket, each with its quote and source link. Read-only: a proposed finding is adopted from the
 * open proposals in the same window (GRPH-2072), so there is one adopt path. Refused findings are
 * listed apart, never inside a bucket.
 *
 * A rescan (GRPH-1953, P92 D5) adds drift notices: `source gone` (an adopted rule nothing at the
 * new commit still supports) and `source moved` (the same rule, cited from another file). They
 * are shown with no checkbox: nothing files, nothing changes, and only a person loosens a rule.
 */
import * as React from "react";

import { useProjectCtx } from "@/features/ProjectContext";
import { useImportRun, useImportRuns } from "@/lib/queries";
import type { ImportFinding } from "@/lib/types";

function Collapsible({ label, count, testId, children }: { label: string; count: number; testId: string; children: React.ReactNode }) {
  const [open, setOpen] = React.useState(false);
  if (count === 0) return null;
  return (
    <section aria-label={label} data-testid={testId}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="text-small font-semibold text-fg"
      >
        {open ? "▾" : "▸"} {label} ({count})
      </button>
      {open && <ul className="mt-1 list-none space-y-0.5">{children}</ul>}
    </section>
  );
}

function Report({ projectId, runId }: { projectId: string; runId: number }) {
  const q = useImportRun(projectId, runId);
  const run = q.data;
  if (!run) return null;

  // A proposed finding with a card is shown in the cards above, never again here.
  const refused = run.findings.filter((f) => f.refused);
  const filed = run.findings.filter((f) => !f.refused);
  const guidance = filed.filter((f) => f.bucket === "gap");
  const external = filed.filter((f) => f.bucket === "external");
  const drift = filed.filter((f) => f.bucket === "notice");

  return (
    <div data-testid="import-report" className="space-y-2 border-t border-line pt-3 text-small text-fg-2">
      <div className="font-mono text-meta text-muted-2">
        Import run {run.id} · commit {run.commit.slice(0, 8)} · by {run.created_by}
      </div>
      <Collapsible label="Unread sources" count={run.sources_unread.length} testId="import-unread">
        {run.sources_unread.map((s) => (
          <li key={s.path} className="truncate font-mono text-meta">
            {s.path}{s.reason ? ` — ${s.reason}` : ""}
          </li>
        ))}
      </Collapsible>
      <Collapsible label="Guidance, no rule yet" count={guidance.length} testId="import-guidance">
        {guidance.map((f) => (
          <li key={f.id} className="truncate"><FindingLine f={f} showText /></li>
        ))}
      </Collapsible>
      <Collapsible label="External, not verified" count={external.length} testId="import-external">
        {external.map((f) => (
          <li key={f.id} className="truncate"><FindingLine f={f} showText /></li>
        ))}
      </Collapsible>
      <Collapsible label="Drift" count={drift.length} testId="import-drift">
        {drift.map((f) => (
          <li key={f.id} className="truncate"><FindingLine f={f} showText /></li>
        ))}
      </Collapsible>
      <Collapsible label="Refused" count={refused.length} testId="import-refused">
        {refused.map((f) => (
          <li key={f.id} className="truncate">
            <FindingLine f={f} showText={false} />
            <span className="text-danger"> · refused: {f.refused}</span>
          </li>
        ))}
      </Collapsible>
    </div>
  );
}

function FindingLine({ f, showText }: { f: ImportFinding; showText: boolean }) {
  return (
    <span>
      {f.bucket === "notice" && f.label && <strong className="mr-1">{f.label}:</strong>}
      <q>{f.quote}</q>{" "}
      {f.source.url ? (
        <a className="underline" href={f.source.url} target="_blank" rel="noreferrer">{f.source.path}</a>
      ) : (
        <span className="font-mono">{f.source.path}</span>
      )}
      {f.text && showText && <span className="text-muted"> — {f.text}</span>}
    </span>
  );
}

/** The newest import run's report, or nothing when the project has never imported. */
export function ImportReport() {
  const { activeId } = useProjectCtx();
  const runs = useImportRuns(activeId ?? "");
  const latest = runs.data?.[0];
  if (!activeId || !latest) return null;
  return <Report projectId={activeId} runId={latest.id} />;
}

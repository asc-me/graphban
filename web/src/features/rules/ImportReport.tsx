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
import { useProjectCtx } from "@/features/ProjectContext";
import { useImportRun, useImportRuns } from "@/lib/queries";
import type { ImportFinding } from "@/lib/types";

export const BUCKET_LABEL: Record<ImportFinding["bucket"], string> = {
  proposed: "Proposed rules",
  external: "EXTERNAL — held outside Graphban, not verified",
  gap: "Guidance (no primitive yet)",
  notice: "Drift (shown, never acted on)",
};
const BUCKETS: ImportFinding["bucket"][] = ["proposed", "external", "gap", "notice"];

function Report({ projectId, runId }: { projectId: string; runId: number }) {
  const q = useImportRun(projectId, runId);
  const run = q.data;
  if (!run) return null;

  const filed = run.findings.filter((f) => !f.refused);
  const refused = run.findings.filter((f) => f.refused);
  const stages = Array.from(new Set(filed.map((f) => f.stage)));

  return (
    <div data-testid="import-report" className="space-y-3 border-t border-line pt-3 text-small text-fg-2">
      <div className="font-mono text-meta text-muted-2">
        import run {run.id} · commit {run.commit.slice(0, 8)} · by {run.created_by}
      </div>
      <p className="text-muted">Proposed findings are adopted from the open proposals above, never here.</p>
      {run.sources_unread.length > 0 && (
        <section aria-label="Unread sources">
          <h4 className="font-semibold text-fg">Unread sources</h4>
          <ul>
            {run.sources_unread.map((s) => (
              <li key={s.path} className="font-mono text-meta">
                {s.path}{s.reason ? ` — ${s.reason}` : ""}
              </li>
            ))}
          </ul>
        </section>
      )}
      {stages.map((stage) => (
        <section key={stage} aria-label={`Stage ${stage}`}>
          <h4 className="font-semibold text-fg">{stage}</h4>
          {BUCKETS.map((b) => {
            const fs = filed.filter((f) => f.stage === stage && f.bucket === b);
            if (!fs.length) return null;
            return (
              <div key={b} className="ml-3">
                <h5 className="text-meta uppercase text-muted-2">{BUCKET_LABEL[b]}</h5>
                <ul className="space-y-1">
                  {fs.map((f) => (
                    <li key={f.id}>
                      <FindingLine f={f} showText={b !== "proposed"} />
                      {f.proposal && f.proposal.status !== "open" && <span> · {f.proposal.status}</span>}
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </section>
      ))}
      {refused.length > 0 && (
        <section aria-label="Refused" data-testid="import-refused">
          <h4 className="font-semibold text-fg">Refused</h4>
          <ul className="space-y-1">
            {refused.map((f) => (
              <li key={f.id}>
                <FindingLine f={f} showText={false} />
                <span className="text-danger"> · refused: {f.refused}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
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

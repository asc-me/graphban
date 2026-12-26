import * as React from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import { errorDetail } from "@/lib/errors";
import { useMe, useMembers } from "@/lib/queries";
import { AUDIT_EXPORT_ROLES, type AuditExportFormat } from "@/lib/types";

function isoDay(d: Date): string {
  return d.toISOString().slice(0, 10);
}

/** The day after `day` (YYYY-MM-DD), so the chosen end day is included in `[start, end)`. */
export function dayAfter(day: string): string {
  const d = new Date(`${day}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + 1);
  return isoDay(d);
}

function save(text: string, name: string, type: string) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

/** Settings → Project → Auditor export (GRPH-P97 §4, GRPH-3131). Every change merged in a range
 * of days, with who built it, who reviewed it and what checked it, as JSON or CSV. Shown only to
 * a project owner or admin — the route refuses anyone else. The file names people by name, never
 * by email address. */
export function AuditExportPanel() {
  const { active } = useProjectCtx();
  const me = useMe();
  const members = useMembers(active?.id ?? "");
  const today = new Date();
  const [start, setStart] = React.useState(isoDay(new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), 1))));
  const [end, setEnd] = React.useState(isoDay(today));
  const [busy, setBusy] = React.useState<AuditExportFormat | null>(null);
  const [error, setError] = React.useState("");

  const role = (members.data ?? []).find((m) => m.user.id === me.data?.id)?.role;
  if (!active || !role || !AUDIT_EXPORT_ROLES.includes(role)) return null;

  const valid = !!start && !!end && start <= end;
  const download = async (format: AuditExportFormat) => {
    setBusy(format);
    setError("");
    try {
      const text = await api.auditExport(active.id, `${start}T00:00:00Z`, `${dayAfter(end)}T00:00:00Z`, format);
      save(text, `audit-export-${active.tag}-${start}-to-${end}.${format}`,
        format === "csv" ? "text/csv" : "application/json");
    } catch (e) {
      setError(errorDetail(e, "Could not download the export"));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="mb-4" data-testid="audit-export">
      <div className="text-body font-medium text-fg-2">Auditor export</div>
      <p className="mb-2 text-[12px] text-faint">
        Every change merged between these days (UTC, both included), with who built it, who reviewed
        it, whether they were independent, its attestations and the security scans at its merged
        head. Changes whose merge time was never recorded are listed separately. People are named,
        never shown by email address. This is evidence, not a compliance verdict. Only a project
        owner or admin can download it.
      </p>
      <div className="flex max-w-xl flex-wrap items-center gap-2">
        <Input type="date" aria-label="First day" value={start} onChange={(e) => setStart(e.target.value)} className="w-40" />
        <span className="text-faint">to</span>
        <Input type="date" aria-label="Last day" value={end} onChange={(e) => setEnd(e.target.value)} className="w-40" />
        <Button size="sm" variant="outline" disabled={!valid || busy !== null} onClick={() => download("csv")}>
          {busy === "csv" ? "Downloading…" : "Download CSV"}
        </Button>
        <Button size="sm" variant="outline" disabled={!valid || busy !== null} onClick={() => download("json")}>
          {busy === "json" ? "Downloading…" : "Download JSON"}
        </Button>
      </div>
      {!valid && <p className="mt-1 text-[12px] text-faint">The first day must not be after the last.</p>}
      {error && <p className="mt-1 text-body text-red-500">{error}</p>}
    </div>
  );
}

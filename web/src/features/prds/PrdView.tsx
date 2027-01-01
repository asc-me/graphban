import { useQueryClient } from "@tanstack/react-query";
import * as React from "react";
import { useLocation, useParams, useSearchParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { diagramFenceSignature } from "./DiagramTextEditor";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Markdown } from "@/lib/markdown";
import { useLeaveGuard } from "@/lib/useLeaveGuard";
import { keys, useGrillState, useIntentDiff, usePrd, usePrdVersions } from "@/lib/queries";
import type { BrokenCitation, PrdStatus } from "@/lib/types";
import { useProjectCtx } from "@/features/ProjectContext";

import { NewPrdReader, PrdBands, PrdEditorView, StatusMenu, useRefreshPrd } from "./PrdEditorView";
import { PrdReadView } from "./PrdReadView";
import { prdStatusMeta } from "./meta";
import { ReaderHeader, errText, useCanWriteProject } from "./SpecReaderView";

type View = "read" | "edit";

/** The PRD page: the header, and the choice between reading and editing. It owns the title
 *  and the body being edited, so both views show the same text. `/prds/new` is unchanged. */
export function PrdView() {
  const { id: routeId = "" } = useParams();
  const { activeId } = useProjectCtx();
  if (routeId === "new") return <NewPrdReader projectId={activeId} />;
  return <ExistingPrd id={routeId} />;
}

function ExistingPrd({ id }: { id: string }) {
  const qc = useQueryClient();
  const { activeId } = useProjectCtx();
  const { data: prd } = usePrd(id);
  const { data: grill } = useGrillState(id);
  const canWrite = useCanWriteProject(prd?.project_id ?? "");
  const [params, setParams] = useSearchParams();
  const { hash } = useLocation();

  const [title, setTitle] = React.useState("");
  const [body, setBody] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [saveErr, setSaveErr] = React.useState("");
  // GRPH-3008: the last save's reply named citations it broke. The save is stored either way.
  const [broken, setBroken] = React.useState<BrokenCitation[]>([]);
  const [loadedId, setLoadedId] = React.useState("");
  const refresh = useRefreshPrd(id, prd?.project_id ?? activeId);
  const { data: versions = [] } = usePrdVersions(id);
  const { data: intent } = useIntentDiff(id);
  const [readingApproved, setReadingApproved] = React.useState(false);
  // The stored text as it was when this page last had nothing unsaved. If the server's
  // text moves past it while there is unsaved text, the person is told (GRPH-3681).
  const seenBody = React.useRef<string | null>(null);
  const [serverMoved, setServerMoved] = React.useState(false);
  // Kept in the open page only: no browser storage, no server copy.
  const ready = !!prd && loadedId === prd.id;
  const dirty = ready && (title !== prd.title || body !== prd.body);
  const guard = useLeaveGuard(dirty);

  React.useEffect(() => {
    if (!ready || !prd) return;
    if (seenBody.current === null || !dirty) {
      seenBody.current = prd.body;
      setServerMoved(false);
    } else if (prd.body !== seenBody.current) {
      setServerMoved(true);
    }
  }, [ready, prd, dirty]);

  // Load the draft when the PRD arrives / changes id.
  React.useEffect(() => {
    if (prd && prd.id !== loadedId) {
      setTitle(prd.title);
      setBody(prd.body);
      setLoadedId(prd.id);
    }
  }, [prd, loadedId]);

  const wanted = params.get("view");
  // Until it is known whether they can write, the page does not pick: no jump from one view to the other.
  if (!prd || loadedId !== prd.id || (canWrite === null && wanted !== "read")) {
    return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  }

  const closed = prd.status === "closed";
  const canEdit = !closed && canWrite === true;
  let view: View;
  if (wanted === "read") view = "read";
  else if (wanted === "edit") view = canEdit ? "edit" : "read";
  else if (hash.length > 1) view = "read";
  else if (params.get("tab") && canEdit) view = "edit";
  else view = prd.status === "draft" && canEdit ? "edit" : "read";

  const switchTo = (next: View) => {
    const p = new URLSearchParams(params);
    p.set("view", next);
    if (next === "read") p.delete("tab");
    setParams(p, { replace: true });
  };

  async function save() {
    setSaving(true);
    setSaveErr("");
    try {
      // A diagram edit on an approved PRD is not a new draft. The baseline stays, and
      // the editors name the rebaseline action instead of writing a copy.
      if (prd?.status === "approved" && prd.body != null
          && diagramFenceSignature(body) !== diagramFenceSignature(prd.body)) {
        setSaveErr("This diagram is part of the approved PRD's frozen baseline. The PRD needs a rebaseline.");
        return;
      }
      // Saving an approved PRD writes the next draft on the same row; the baseline stays
      // what default search returns. A closed PRD is terminal and the server says so.
      const saved = await api.updatePrd(id, prd?.status === "approved" ? { title, body, status: "draft" } : { title, body });
      setBroken(saved?.broken_citations ?? []);
      refresh();
    } catch (e) {
      setSaveErr(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function setStatus(status: PrdStatus) {
    setSaveErr("");
    try {
      await api.updatePrd(id, { status });
      refresh();
    } catch (e) {
      setSaveErr(errText(e));
    }
  }

  async function snapshot() {
    const note = window.prompt("Version note", "Version snapshot.");
    if (note === null) return;
    if (dirty) await api.updatePrd(id, { title, body });
    await api.snapshotPrd(id, note);
    refresh();
    qc.invalidateQueries({ queryKey: keys.prdVersions(id) });
  }

  // An approved PRD that was edited is a draft row while the approved version governs.
  const approvedVersion = intent?.baseline_version ?? null;
  const newerDraft = prd.status === "draft" && !!approvedVersion;
  const approvedLabel = approvedVersion ? approvedVersion.replace(/^v/i, "") : "";
  const approvedText = approvedVersion ? versions.find((v) => v.version.replace(/^v/i, "") === approvedLabel && v.body) : undefined;
  const showSave = view === "edit" || dirty;
  const meta = prdStatusMeta(prd.status);

  return (
    // On a phone the bars above the body take most of the screen, so the page scrolls and
    // the body keeps a height of its own (GRPH-3651).
    <div className="flex h-full min-h-0 flex-col max-md:overflow-y-auto" data-testid="prd-view" data-view={view}>
      <ReaderHeader kind="PRD">
        <span className="font-mono text-small text-faint">{prd.id}</span>
        {view === "read" || closed ? (
          // Read wraps the title and never cuts it (GRPH-3682); the field is for Edit.
          <h1
            aria-label="PRD title"
            data-testid="prd-title"
            className="min-w-0 flex-1 text-[15px] font-semibold [overflow-wrap:anywhere] max-md:order-last max-md:basis-full"
          >
            {title}
          </h1>
        ) : (
          <input
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            aria-label="PRD title"
            className="min-w-0 flex-1 bg-transparent text-[15px] font-semibold outline-none max-md:order-last max-md:basis-full"
          />
        )}
        {canWrite ? (
          <StatusMenu status={prd.status} onChange={setStatus} complete={!!grill?.complete} />
        ) : (
          <span className="inline-flex items-center gap-1.5 rounded-md border border-control px-2 py-1" data-testid="prd-status">
            <span className="h-1.5 w-1.5 rounded-full" style={{ background: meta.color }} />
            <span className="font-mono text-[10.5px] uppercase tracking-wide" style={{ color: meta.color }}>{meta.label}</span>
          </span>
        )}
        <span className="rounded-md bg-surface-4 px-2 py-1 font-mono text-[10px] text-muted-2">{prd.version}</span>
        {canEdit && (
          <div className="flex items-center gap-1 rounded-lg border border-line-2 bg-surface-2 p-0.5" role="group" aria-label="View" data-testid="prd-view-switch">
            {(["read", "edit"] as const).map((v) => (
              <button
                key={v}
                type="button"
                onClick={() => switchTo(v)}
                aria-pressed={view === v}
                data-testid={`prd-view-${v}`}
                className={cn("rounded-md px-3 py-1 text-[11.5px]", view === v ? "bg-surface-4 text-fg" : "text-muted")}
              >
                {v === "read" ? "Read" : "Edit"}
              </button>
            ))}
          </div>
        )}
        {view === "edit" && (
          <Button variant="outline" size="sm" onClick={snapshot}>
            Snapshot
          </Button>
        )}
        {showSave && (
          <Button
            size="sm"
            onClick={save}
            disabled={closed || !dirty || saving}
            data-testid="prd-save"
            // A closed PRD takes no edits, so it shows no lit "Saved" either (GRPH-2140).
            className={cn(!closed && !dirty && !saving && "disabled:bg-accent/55 disabled:text-bg disabled:opacity-100")}
          >
            {closed ? "Closed" : saving ? "Saving…" : dirty ? "Save" : "Saved"}
          </Button>
        )}
      </ReaderHeader>
      {/* Edit has the facts above the text; Read shows them under it (`PrdReadView`). The
          approved version's text is not `PrdReadView`, so it keeps them above. */}
      <PrdBands
        prd={prd} body={body} saveErr={saveErr} broken={broken} refresh={refresh}
        factsAboveText={view === "edit" || (readingApproved && !!approvedText)}
      />
      {serverMoved && dirty && (
        <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="prd-server-changed">
          This PRD changed on the server. Your unsaved text is kept; saving replaces the server's text with yours.
        </p>
      )}
      {view === "edit" ? (
        <PrdEditorView prd={prd} body={body} setBody={setBody} closed={closed} />
      ) : readingApproved && approvedText ? (
        <div className="min-h-0 flex-1 overflow-y-auto p-5" data-testid="prd-approved-text">
          <div className="mx-auto max-w-3xl">
            <p className="mb-3 flex items-center gap-3 text-small text-muted">
              <span>Version {approvedLabel}, the approved one.</span>
              <button type="button" className="text-accent underline" onClick={() => setReadingApproved(false)} data-testid="prd-back-to-draft">
                Back to the draft
              </button>
            </p>
            <Markdown source={approvedText.body} />
          </div>
        </div>
      ) : (
        <PrdReadView
          prd={prd}
          body={body}
          unsaved={dirty}
          onSave={save}
          saving={saving}
          approved={newerDraft && approvedLabel ? { version: approvedLabel, text: approvedText ?? null } : null}
          onOpenApproved={() => setReadingApproved(true)}
        />
      )}
      <Dialog open={!!guard.pending} onOpenChange={(o) => { if (!o) guard.stay(); }}>
        <DialogContent data-testid="leave-dialog">
          <DialogHeader>
            <DialogTitle>Leave without saving?</DialogTitle>
            <DialogDescription>You have text in this PRD that is not saved.</DialogDescription>
          </DialogHeader>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={guard.stay} data-testid="leave-stay">Stay</Button>
            <Button size="sm" onClick={guard.leave} data-testid="leave-confirm">Leave without saving</Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}

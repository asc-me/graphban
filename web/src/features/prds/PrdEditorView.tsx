import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, ChevronDown, Copy, FlaskConical, ListChecks } from "lucide-react";
import * as React from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";

import { NoModelBanner } from "@/components/NoModelBanner";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { DiagramBaselineRefusal } from "@/lib/diagram-baseline";
import { lineDiff } from "@/lib/diff";
import { Markdown } from "@/lib/markdown";
import { publicApi } from "@/lib/publicApi";
import { keys, useDismissPrdRenumber, useGrillState, useIntentDiff, useItems, useCloseReport, usePrd, usePrdRenumbers, usePrdRequests, usePrdVersions, useSpecPrd, useUpdateItem } from "@/lib/queries";
import { useProjectCtx } from "@/features/ProjectContext";
import type { BrokenCitation, Item, PrdStatus, PrdVersion, PrototypeVerdictOut } from "@/lib/types";

import { AssistantPanel } from "@/features/assistant/AssistantPanel";
import { GrillPanel } from "./GrillPanel";
import { PRD_SETTABLE_STATUSES, PRD_STATUS_META, prdStatusMeta } from "./meta";
import { ApprovalEval } from "./ApprovalEval";
import { ApprovedIsEarned, GrillProgress } from "./GrillProgress";
import { PrdRequestsPanel } from "./PrdRequests";
import { useCanWriteProject, useOpenAtHeading } from "./SpecReaderView";
import { AcceptancePanel } from "./AcceptancePanel";
import { IntentDiff } from "./IntentDiff";
import { WatcherOptInBand } from "./WatcherOptInBand";
import { TargetActivity } from "@/features/activity/TargetActivity";
import { CitedByList, DesignSetSummary, HashChip, LinkedItemsList, PrdReferenceDocuments, PrdSpecsPanel, ReaderHeader, errText } from "./SpecReaderView";
import { diagramFenceSignature, DiagramTextSlot } from "./DiagramTextEditor";
import { RenumberNotice } from "./RenumberNotice";

const AI_COMMANDS = [
  { key: "expand", label: "Expand" },
  { key: "risks", label: "Generate risks" },
  { key: "summarize", label: "Summarize" },
];

/** PRD-47 S4 — seven tabs over the existing editor. The ids are what the tab strip is
 *  asserted on, so they travel into the DOM as `data-tab` rather than being reachable
 *  only through the labels. */
type RightTab = "preview" | "requests" | "assistant" | "grill" | "coverage" | "acceptance" | "history";

/** Why a status is visible in the menu and cannot be picked (GRPH-1319). */
const UNSETTABLE: Record<"approved" | "closed", string> = {
  approved: "Finishing the grill approves a PRD; it is not picked.",
  closed: "Closing the PRD closes it; it is not picked.",
};

/** The PRD document of the Spec reader (GRPH-1319). Also the editor it always was: the
 *  views below operate on the PRD that is open. `/prds/new` is an empty draft with no id;
 *  the first save creates it. */
export function PrdEditorView() {
  const { id: routeId = "" } = useParams();
  const isNew = routeId === "new";
  const id = isNew ? "" : routeId;
  const qc = useQueryClient();
  const { activeId } = useProjectCtx();
  const { data: prd } = usePrd(id);
  const { data: renumbers = [] } = usePrdRenumbers(id);
  const dismissRenumber = useDismissPrdRenumber(id);
  const { data: facts } = useSpecPrd(prd?.project_id ?? "", id);
  const { data: versions = [] } = usePrdVersions(id);
  const { data: grill } = useGrillState(id);
  const { data: diff } = useIntentDiff(id);

  const [title, setTitle] = React.useState("");
  const [body, setBody] = React.useState("");
  // The list's request dots open the editor on `?tab=requests`.
  const [params] = useSearchParams();
  const [rightTab, setRightTab] = React.useState<RightTab>(params.get("tab") === "requests" ? "requests" : "preview");
  // Below `md` one pane shows at a time (GRPH-3651). Both stay mounted, so switching
  // keeps the unsaved text; "view" is the right pane, whichever tab it holds.
  const [phonePane, setPhonePane] = React.useState<"source" | "view">("view");
  const showTab = (tab: RightTab) => {
    setRightTab(tab);
    setPhonePane("view");
  };
  // A search hit or a `@prd:` citation names a heading in the address (GRPH-3000).
  useOpenAtHeading(rightTab === "preview" && body !== "");
  const { data: linkedReqs = [] } = usePrdRequests(id);
  // An item whose `prd_id` is this PRD is linked to it, whether or not anyone also ran
  // link_prd on it (GRPH-2140): decompose files items that way, and the chip used to read
  // "0 items" beside a Coverage tab listing them done.
  const { data: projectItems = [] } = useItems(prd?.project_id);
  const [diffVersion, setDiffVersion] = React.useState<PrdVersion | null>(null);
  const [saving, setSaving] = React.useState(false);
  const [saveErr, setSaveErr] = React.useState("");
  // GRPH-3008: the last save's reply named citations it broke. The save is stored either way.
  const [broken, setBroken] = React.useState<BrokenCitation[]>([]);
  const [aiBusy, setAiBusy] = React.useState<string | null>(null);

  // Load draft when the PRD arrives / changes id.
  React.useEffect(() => {
    if (prd) {
      setTitle(prd.title);
      setBody(prd.body);
    }
  }, [prd?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  if (isNew) {
    return <NewPrdReader projectId={activeId} />;
  }
  if (!prd) {
    return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  }

  const dirty = title !== prd.title || body !== prd.body;
  const closed = prd.status === "closed";
  const diagramLocked = prd.status === "approved" ? { prdId: id } : undefined;
  // The parser that guards the lock also says whether there is a diagram to talk about.
  const hasDiagram = diagramFenceSignature(body) !== "";
  const linkedIds = linkedItemIds(prd.id, prd.linked, projectItems);

  const refresh = () => {
    qc.invalidateQueries({ queryKey: keys.prd(id) });
    qc.invalidateQueries({ queryKey: keys.prds });
    qc.invalidateQueries({ queryKey: ["spec-prd"] });
    // Specs keeps this list for 15s. A save changes the row's status and live hash.
    qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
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

  async function runAi(command: string) {
    setAiBusy(command);
    try {
      const { text } = await api.prdAi(id, command);
      setBody((b) => `${b.trimEnd()}\n\n${text.trim()}\n`);
      showTab("preview");
    } finally {
      setAiBusy(null);
    }
  }


  return (
    // On a phone the bars above the body take most of the screen, so the page scrolls and
    // the body keeps a height of its own (GRPH-3651).
    <div className="flex h-full min-h-0 flex-col max-md:overflow-y-auto">
      {/* Header */}
      <ReaderHeader kind="PRD">
        <span className="font-mono text-small text-faint">{prd.id}</span>
        <input
          value={title}
          readOnly={closed}
          onChange={(e) => setTitle(e.target.value)}
          aria-label="PRD title"
          className="min-w-0 flex-1 bg-transparent text-[15px] font-semibold outline-none max-md:order-last max-md:basis-full"
        />
        <StatusMenu status={prd.status} onChange={setStatus} complete={!!grill?.complete} />
        <span className="rounded-md bg-surface-4 px-2 py-1 font-mono text-[10px] text-muted-2">{prd.version}</span>
        <Button variant="outline" size="sm" onClick={snapshot}>
          Snapshot
        </Button>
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
      </ReaderHeader>

      <SpecFactsBand status={prd.status} facts={facts} closed={closed} />
      <PrdSpecsPanel projectId={prd.project_id} facts={facts} body={prd.body} />
      {closed && <SpecLivePanel prdId={id} projectId={prd.project_id} facts={facts} onAnswered={refresh} />}
      {diagramLocked && <RebaselineAction prdId={id} hasDiagram={hasDiagram} onDone={refresh} />}
      <RenumberNotice
        notices={renumbers}
        busy={dismissRenumber.isPending}
        onDismiss={(noticeId) => dismissRenumber.mutate(noticeId)}
      />
      <WatcherOptInBand prdId={id} />
      {saveErr && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{saveErr}</p>}
      {broken.length > 0 && (
        <div className="mx-5 mt-2 text-small text-st-blocked" data-testid="broken-citations">
          <p>Saved. This save broke {broken.length === 1 ? "a citation" : `${broken.length} citations`} in other documents, which cite a heading it removed or renamed:</p>
          <ul className="ml-4 list-disc">
            {broken.map((c) => (
              <li key={`${c.source_kind}:${c.source_id}:${c.token}`} data-testid="broken-citation">
                <span className="font-mono text-small">{c.source_id}</span> cites <span className="font-mono text-small">{c.token}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Toolbar */}
      <div className="flex flex-none items-center gap-2 border-b border-line px-5 py-2 max-md:flex-wrap">
        <span className="mr-1 font-mono text-[10px] uppercase tracking-wide text-faint">AI</span>
        {AI_COMMANDS.map((c) => (
          <button
            key={c.key}
            onClick={() => runAi(c.key)}
            disabled={closed || !!aiBusy}
            title={closed ? "A closed PRD takes no edits" : undefined}
            className="inline-flex items-center gap-1.5 rounded-lg border border-purple/20 bg-purple/10 px-2.5 py-1 text-[11.5px] text-purple-2 transition-colors hover:border-purple/40 disabled:opacity-50"
          >
            <span aria-hidden>✦</span>
            {aiBusy === c.key ? "…" : c.label}
          </button>
        ))}
        <button
          onClick={() => showTab("grill")}
          data-testid="prd-grill"
          // The server refuses a grill on a closed PRD, so the button says so (GRPH-2210).
          disabled={closed}
          title={closed ? "A closed PRD takes no edits" : "Interactively grill this PRD — the agent asks clarifying questions to sharpen it before building"}
          className="inline-flex items-center gap-1.5 rounded-lg border border-accent/15 bg-accent/10 px-2.5 py-1 text-[11.5px] text-accent transition-colors hover:border-accent/30 disabled:opacity-50"
        >
          Grill
        </button>
        <div className="ml-auto flex items-center gap-2 max-md:ml-0 max-md:w-full max-md:flex-col max-md:items-start">
          <LinkedButton itemCount={linkedIds.length} requestCount={linkedReqs.length} requestVotes={linkedReqs.reduce((n, r) => n + r.votes, 0)} onClick={() => showTab("requests")} />
          <div className="flex items-center gap-1 rounded-lg border border-line-2 bg-surface-2 p-0.5 max-md:w-full max-md:overflow-x-auto" data-testid="prd-editor-tabs">
            <TabBtn id="preview" active={rightTab === "preview"} onClick={() => showTab("preview")} label="Preview" />
            <TabBtn id="requests" active={rightTab === "requests"} onClick={() => showTab("requests")} label="Linked" />
            <TabBtn id="assistant" active={rightTab === "assistant"} onClick={() => showTab("assistant")} label="Assistant" />
            <TabBtn id="grill" active={rightTab === "grill"} onClick={() => showTab("grill")} label="Grill" />
            <TabBtn id="coverage" active={rightTab === "coverage"} onClick={() => showTab("coverage")} label="Coverage" />
            <TabBtn id="acceptance" active={rightTab === "acceptance"} onClick={() => showTab("acceptance")} label="Acceptance" />
            <TabBtn id="history" active={rightTab === "history"} onClick={() => showTab("history")} label="History" />
          </div>
        </div>
      </div>

      <NoModelBanner className="mx-5 mt-2 flex-none" />

      {/* Body: editor | right pane. A diagram fence can open as its own text beside a preview. */}
      <div className="flex min-h-0 flex-1 flex-col max-md:h-[75vh] max-md:flex-none">
      <DiagramTextSlot body={body} onBody={setBody} readOnly={closed} diagramLocked={diagramLocked} projectId={prd.project_id}>
      <div className="flex flex-none gap-1 border-b border-line px-5 py-1.5 md:hidden" role="group" aria-label="Pane" data-testid="prd-pane-switch">
        <PaneBtn label="Source" active={phonePane === "source"} onClick={() => setPhonePane("source")} />
        <PaneBtn label="Preview" active={phonePane === "view" && rightTab === "preview"} onClick={() => showTab("preview")} />
      </div>
      <div className="grid min-h-0 flex-1 grid-cols-2 max-md:grid-cols-1">
        <div className={cn("flex min-h-0 flex-col", phonePane !== "source" && "max-md:hidden")} data-testid="prd-source-pane">
        {diagramLocked && hasDiagram && <DiagramBaselineRefusal prdId={id} className="px-5" />}
        <textarea
          value={body}
          readOnly={closed}
          aria-label="PRD source"
          data-testid="prd-source"
          onChange={(e) => {
            const next = e.target.value;
            if (diagramLocked && diagramFenceSignature(next) !== diagramFenceSignature(body)) return;
            setBody(next);
          }}
          spellCheck={false}
          className={cn(
            "min-h-0 flex-1 resize-none border-r border-control bg-surface/40 p-5 font-mono text-body leading-relaxed text-fg-2 outline-none max-md:border-r-0",
            closed && "cursor-default text-muted",
          )}
        />
        </div>
        <div className={cn("min-h-0 overflow-y-auto p-5", phonePane !== "view" && "max-md:hidden")} data-testid="prd-view-pane">
          {rightTab === "preview" ? (
            <Markdown source={body} onChange={closed ? undefined : setBody} diagramLocked={diagramLocked} />
          ) : rightTab === "requests" ? (
            <div className="space-y-3">
              <div className="flex justify-end">
                <LinkItemsMenu prdId={id} linked={prd.linked} onChange={refresh} />
              </div>
              <LinkedItemsList projectId={prd.project_id} linked={linkedIds} />
              <PrdReferenceDocuments projectId={prd.project_id} prdId={prd.id} />
              <CitedByList citedBy={prd.cited_by} state={prd.cited_by_state} />
              <PrdRequestsPanel prdId={id} projectId={prd.project_id} />
            </div>
          ) : rightTab === "assistant" ? (
            <AssistantPanel entityType="prd" entityId={id} projectId={prd.project_id} />
          ) : rightTab === "grill" ? (
            <div className="flex min-h-0 flex-1 flex-col gap-3">
              {diff && <IntentDiff diff={diff} />}
              {grill && <GrillProgress state={grill} prdId={id} />}
              <ApprovalEval prdId={id} grillComplete={!!grill?.complete} />
              <div className="min-h-0 flex-1">
                <GrillPanel prdId={id} projectId={prd.project_id} onApply={(b) => { setBody(b); setRightTab("preview"); }} />
              </div>
            </div>
          ) : rightTab === "coverage" ? (
            <CoveragePanel prdId={id} projectId={prd.project_id} onDecomposed={refresh} />
          ) : rightTab === "acceptance" ? (
            <AcceptancePanel prdId={id} />
          ) : (
            <>
              <VersionHistory
                versions={versions}
                currentVersion={prd.version}
                diffVersion={diffVersion}
                onSelect={setDiffVersion}
                draftBody={body}
              />
              <TargetActivity projectId={prd.project_id} targetType="prd" targetId={id} />
            </>
          )}
        </div>
      </div>
      </DiagramTextSlot>
      </div>
    </div>
  );
}

/** One half of the phone's Source / Preview switch. */
function PaneBtn({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={cn("rounded-md px-3 py-1 text-[11.5px]", active ? "bg-surface-4 text-fg" : "text-muted")}
    >
      {label}
    </button>
  );
}

/** The rebaseline action an approved diagram links to. The baseline stays until the grill earns a new one. */
function RebaselineAction({ prdId, hasDiagram, onDone }: { prdId: string; hasDiagram: boolean; onDone: () => void }) {
  const [reasonType, setReasonType] = React.useState("correction");
  const [reason, setReason] = React.useState("");
  const [err, setErr] = React.useState("");
  const [busy, setBusy] = React.useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setErr("");
    try {
      await api.requestRebaseline(prdId, { reason_type: reasonType, reason });
      setReason("");
      onDone();
    } catch (e) {
      setErr(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      id="request-rebaseline"
      data-testid="request-rebaseline"
      onSubmit={submit}
      className="flex flex-none flex-wrap items-center gap-2 border-b border-line px-5 py-2 text-small text-muted"
    >
      <span className="text-fg-2">
        Request a rebaseline to change {hasDiagram ? "a diagram in " : ""}this approved PRD.
      </span>
      <select
        aria-label="Rebaseline reason type"
        value={reasonType}
        onChange={(e) => setReasonType(e.target.value)}
        className="rounded border border-control bg-surface px-1 py-0.5"
      >
        <option value="learning">learning</option>
        <option value="scope-change">scope-change</option>
        <option value="correction">correction</option>
      </select>
      <input
        aria-label="Rebaseline reason"
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        className="min-w-48 flex-1 rounded border border-control bg-surface px-1.5 py-0.5 text-fg-2"
      />
      <button
        type="submit"
        data-testid="request-rebaseline-submit"
        disabled={busy || !reason.trim()}
        className="rounded border border-control px-2 py-0.5 text-fg-2 disabled:opacity-50"
      >
        {busy ? "Requesting…" : "Request rebaseline"}
      </button>
      {err && <p className="basis-full text-st-blocked" data-testid="rebaseline-error">{err}</p>}
    </form>
  );
}

/** Status, hashes and the design set: what the reader says about the document it opened. */
function SpecFactsBand({ status, facts, closed }: { status: PrdStatus; facts?: import("@/lib/api").SpecPrdFacts; closed: boolean }) {
  return (
    <div className="flex flex-none flex-wrap items-center gap-x-4 gap-y-1 border-b border-line px-5 py-2 text-small text-muted" data-testid="spec-facts">
      {facts?.baseline_hash ? (
        <HashChip label="baseline" hash={facts.baseline_hash} />
      ) : facts ? (
        <span className="font-mono text-[10.5px] text-faint" data-testid="no-baseline">no baseline</span>
      ) : null}
      {facts && status !== "approved" && facts.baseline_hash && <HashChip label="live" hash={facts.content_hash} />}
      {status === "draft" && (
        <span data-testid="draft-line">A draft is not the spec. Default search does not return it.</span>
      )}
      {status === "approved" && facts?.baseline_hash && (
        <span data-testid="approved-line">Saving writes the next draft. This baseline stays what search returns.</span>
      )}
      {closed && <span data-testid="closed-line">A closed PRD takes no edits. Changes after the close become a new PRD.</span>}
      {facts?.design_set && <DesignSetSummary ds={facts.design_set} />}
    </div>
  );
}

/** GRPH-3388: a PRD closed with deferred work leaves each version it produced approved until a
 *  person says it is live. Only "Mark live" is offered: the server stores a true answer and
 *  nothing for false, so a "not live" reply could not be told from no reply. Leaving a version
 *  alone is the not-live answer. A version already live, or one a newer lock superseded, is not
 *  asked about. Without write access the state shows and the controls do not. */
function SpecLivePanel({ prdId, projectId, facts, onAnswered }: {
  prdId: string; projectId: string; facts?: import("@/lib/api").SpecPrdFacts; onAnswered: () => void;
}) {
  const { data: report } = useCloseReport(prdId);
  const canWrite = useCanWriteProject(projectId);
  const [err, setErr] = React.useState<Record<string, string>>({});
  const [busy, setBusy] = React.useState("");
  const deferred = !!report?.closed?.dispositions?.some((d) => d.disposition === "deferred");
  if (!deferred) return null;
  const waiting = (facts?.specs ?? []).filter(
    (s) => s.relation === "changes" && s.version && s.version_state === "approved");
  if (!waiting.length) return null;

  async function markLive(key: string) {
    setBusy(key);
    setErr((e) => ({ ...e, [key]: "" }));
    try {
      await api.answerSpecLive(prdId, { [key]: true });
      onAnswered();
    } catch (e) {
      setErr((m) => ({ ...m, [key]: errText(e) }));
    } finally {
      setBusy("");
    }
  }

  return (
    <div className="flex-none border-b border-line px-5 py-2 text-small" data-testid="spec-live">
      <div className="text-muted">
        This PRD closed with work deferred. These versions stay approved until a person marks them live.
      </div>
      <ul className="mt-1 space-y-1">
        {waiting.map((s) => {
          const key = `${s.slug}@${s.version}`;
          return (
            <li key={key} className="flex flex-wrap items-center gap-2" data-testid="spec-live-row">
              <span className="font-mono text-meta">{key}</span>
              <span className="text-muted">approved, not live</span>
              {canWrite && (
                <Button size="sm" variant="outline" disabled={busy === key} onClick={() => markLive(key)}>
                  Mark live
                </Button>
              )}
              {err[key] && <span role="alert" className="text-red-500" data-testid="spec-live-error">{err[key]}</span>}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** An empty draft with no id and no baseline. The first save creates the PRD. */
function NewPrdReader({ projectId }: { projectId: string }) {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [title, setTitle] = React.useState("");
  const [body, setBody] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [err, setErr] = React.useState("");

  async function save() {
    setSaving(true);
    setErr("");
    try {
      const prd = await api.createPrd(projectId, title.trim() || "Untitled PRD", "blank", body);
      qc.invalidateQueries({ queryKey: keys.prds });
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
      navigate(`/prds/${prd.id}`, { replace: true });
    } catch (e) {
      setErr(errText(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="new-prd-reader">
      <ReaderHeader kind="PRD">
        <span className="font-mono text-small text-faint">no id yet</span>
        <input
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="Title"
          className="min-w-0 flex-1 bg-transparent text-[15px] font-semibold outline-none placeholder:text-faint"
        />
        <Button size="sm" onClick={save} disabled={saving || !projectId}>{saving ? "Saving…" : "Save"}</Button>
      </ReaderHeader>
      <div className="flex flex-none items-center gap-4 border-b border-line px-5 py-2 text-small text-muted" data-testid="spec-facts">
        <span className="font-mono text-[10.5px] text-faint" data-testid="no-baseline">no baseline</span>
        <span data-testid="draft-line">A draft is not the spec. Default search does not return it.</span>
      </div>
      {err && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{err}</p>}
      <DiagramTextSlot body={body} onBody={setBody}>
      <div className="grid min-h-0 flex-1 grid-cols-2">
        <textarea
          value={body}
          onChange={(e) => setBody(e.target.value)}
          spellCheck={false}
          className="min-h-0 resize-none border-r border-control bg-surface/40 p-5 font-mono text-body leading-relaxed text-fg-2 outline-none"
        />
        <div className="min-h-0 overflow-y-auto p-5">
          <Markdown source={body} onChange={setBody} />
        </div>
      </div>
      </DiagramTextSlot>
    </div>
  );
}

function TabBtn({ id, active, onClick, label }: { id: RightTab; active: boolean; onClick: () => void; label: string }) {
  return (
    <button
      onClick={onClick}
      data-testid="prd-editor-tab"
      data-tab={id}
      className={cn(
        "flex-none rounded-md px-2 py-1 text-[11.5px] transition-colors",
        active ? "bg-surface-4 text-fg" : "text-muted hover:text-fg-2",
      )}
    >
      {label}
    </button>
  );
}

function StatusMenu({
  status,
  onChange,
  complete,
}: {
  status: PrdStatus;
  onChange: (s: PrdStatus) => void;
  complete: boolean;
}) {
  const meta = prdStatusMeta(status);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button className="inline-flex items-center gap-1.5 rounded-md border border-control px-2 py-1 hover:border-control-hover">
          <span className="h-1.5 w-1.5 rounded-full" style={{ background: meta.color }} />
          <span className="font-mono text-[10.5px] uppercase tracking-wide" style={{ color: meta.color }}>
            {meta.label}
          </span>
          <ChevronDown size={11} className="text-faint" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        {/* `approved` is REACHED, not picked (PRD-15). Offering it would be a control
            whose every use the server refuses. */}
        {PRD_SETTABLE_STATUSES.map((s) => (
          <DropdownMenuItem key={s} onSelect={() => onChange(s)}>
            <span className="h-1.5 w-1.5 rounded-full" style={{ background: PRD_STATUS_META[s].color }} />
            <span className="font-mono text-small uppercase tracking-wide" style={{ color: PRD_STATUS_META[s].color }}>
              {PRD_STATUS_META[s].label}
            </span>
          </DropdownMenuItem>
        ))}
        {/* Visible and refused, each with its reason (GRPH-1319). */}
        {(["approved", "closed"] as const).map((s) => (
          <DropdownMenuItem key={s} disabled data-testid={`status-refused-${s}`}>
            <span className="h-1.5 w-1.5 rounded-full" style={{ background: PRD_STATUS_META[s].color }} />
            <span className="font-mono text-small uppercase tracking-wide" style={{ color: PRD_STATUS_META[s].color }}>
              {PRD_STATUS_META[s].label}
            </span>
            <span className="ml-2 text-meta text-faint">{UNSETTABLE[s]}</span>
          </DropdownMenuItem>
        ))}
        <ApprovedIsEarned complete={complete} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Items linked to a PRD: the explicit links plus every item carrying its `prd_id` (GRPH-2140). */
export function linkedItemIds(prdId: string, explicit: string[], items: Pick<Item, "id" | "prd_id">[]): string[] {
  const ids = [...explicit];
  for (const it of items) {
    if (it.prd_id === prdId && !ids.includes(it.id)) ids.push(it.id);
  }
  return ids;
}

function LinkedButton({
  itemCount,
  requestCount,
  requestVotes,
  onClick,
}: {
  itemCount: number;
  requestCount: number;
  requestVotes: number;
  onClick: () => void;
}) {
  return (
    <button
      onClick={onClick}
      data-testid="prd-linked-button"
      title={`${requestCount} linked requests · ${requestVotes} votes`}
      className="inline-flex items-center gap-1.5 rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-muted hover:text-fg"
    >
      Linked · {itemCount} items · {requestCount} requests
    </button>
  );
}

function LinkItemsMenu({ prdId, linked, onChange }: { prdId: string; linked: string[]; onChange: () => void }) {
  const { data: items = [] } = useItems();
  async function toggle(itemId: string, add: boolean) {
    await api.linkPrd(prdId, itemId, add);
    onChange();
  }
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button className="inline-flex items-center gap-1.5 rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-muted hover:text-fg">
          Link items · {linked.length}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-h-[320px] w-[300px] overflow-y-auto">
        <DropdownMenuLabel>Link tracker items</DropdownMenuLabel>
        {items.map((it) => {
          const on = linked.includes(it.id);
          return (
            <DropdownMenuItem
              key={it.id}
              onSelect={(e) => {
                e.preventDefault();
                toggle(it.id, !on);
              }}
            >
              <span className={cn("h-3 w-3 flex-none rounded border", on ? "border-accent bg-accent" : "border-line-hover")} />
              <span className="w-[46px] flex-none font-mono text-[10px] text-faint">{it.id}</span>
              <span className="min-w-0 flex-1 truncate">{it.title}</span>
            </DropdownMenuItem>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function VersionHistory({
  versions,
  currentVersion,
  diffVersion,
  onSelect,
  draftBody,
}: {
  versions: PrdVersion[];
  currentVersion: string;
  diffVersion: PrdVersion | null;
  onSelect: (v: PrdVersion | null) => void;
  draftBody: string;
}) {
  return (
    <div>
      <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">Version history</div>
      <div className="space-y-1.5">
        {versions.map((v) => (
          <button
            key={v.id}
            onClick={() => onSelect(diffVersion?.id === v.id ? null : v)}
            className={cn(
              "flex w-full items-start gap-2.5 rounded-[10px] border p-2.5 text-left transition-colors",
              diffVersion?.id === v.id ? "border-control-hover bg-surface-3" : "border-control bg-surface-2 hover:border-control-hover",
            )}
          >
            <span className="rounded bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2">{v.version}</span>
            <div className="min-w-0 flex-1">
              <div className="text-[12px] text-fg-2">{v.note}</div>
              <div className="font-mono text-[10px] text-faint">{v.date}</div>
            </div>
            {v.version === currentVersion && (
              <span className="font-mono text-[9px] uppercase text-accent">current</span>
            )}
          </button>
        ))}
      </div>

      {diffVersion && diffVersion.body && (
        <div className="mt-4">
          <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">
            Diff · {diffVersion.version} → draft
          </div>
          <div className="overflow-x-auto rounded-lg border border-line-2 bg-surface-2 p-2 font-mono text-small leading-relaxed">
            {lineDiff(diffVersion.body, draftBody).map((op, i) => (
              <div
                key={i}
                className={cn(
                  "whitespace-pre-wrap px-1",
                  op.type === "add" && "bg-[rgba(95,208,122,0.12)] text-st-done",
                  op.type === "del" && "bg-[rgba(255,107,107,0.1)] text-st-blocked line-through",
                  op.type === "same" && "text-muted",
                )}
              >
                {op.type === "add" ? "+ " : op.type === "del" ? "- " : "  "}
                {op.text || " "}
              </div>
            ))}
          </div>
        </div>
      )}
      {diffVersion && !diffVersion.body && (
        <p className="mt-3 text-[12px] text-faint">This historical version has no stored body snapshot.</p>
      )}
    </div>
  );
}

export function CoveragePanel({ prdId, projectId, onDecomposed }: { prdId: string; projectId: string; onDecomposed: () => void }) {
  const qc = useQueryClient();
  const [busy, setBusy] = React.useState(false);
  const [protoOpen, setProtoOpen] = React.useState<string | null>(null);
  const { data: cov } = useQuery({
    queryKey: ["prd-coverage", prdId],
    queryFn: () => api.prdCoverage(prdId),
  });
  // The nudge names a count; the handoff acts on items. Coverage carries per-section
  // `item_ids`, and the tracker's list is already cached — no new endpoint needed to
  // know WHICH items in this section are still prototype-first.
  const { data: items = [] } = useItems(projectId);

  const [fillErr, setFillErr] = React.useState("");
  async function fillGaps() {
    setBusy(true);
    setFillErr("");
    try {
      await api.decomposePrd(prdId, true);
      await qc.invalidateQueries({ queryKey: ["prd-coverage", prdId] });
      qc.invalidateQueries({ queryKey: keys.items });
      onDecomposed();
    } catch (e) {
      setFillErr(String((e as Error).message || e));
    } finally {
      setBusy(false);
    }
  }

  if (!cov) return <p className="text-[13px] text-muted">Loading coverage…</p>;
  // Coverage counts the sections that demand work. Framing (Problem, Goals, …) never gets
  // items, so counting it read "2/8" on a PRD with nothing left to build (GRPH-2140).
  const demanding = cov.sections.filter((s) => s.implementable);
  const framing = cov.sections.length - demanding.length;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <div className="text-[13px] text-fg-2">
            {demanding.filter((s) => !s.gap).length}/{demanding.length} sections covered · {cov.percent_done}% done
          </div>
          {framing > 0 && (
            <div className="mt-0.5 font-mono text-[10.5px] text-faint" data-testid="coverage-framing-note">
              {framing} framing section{framing === 1 ? "" : "s"} left out — framing never gets items
            </div>
          )}
          <div className="mt-1 h-1.5 w-48 overflow-hidden rounded-full bg-surface-4">
            <div className="h-full rounded-full bg-accent" style={{ width: `${cov.percent_done}%` }} />
          </div>
          {!cov.shaped && (
            <div className="mt-1.5 font-mono text-[10.5px] text-faint">
              No sections yet — not a clean pass
            </div>
          )}
          {cov.shaped && cov.empty_sections.length > 0 && (
            <div className="mt-1.5 font-mono text-[10.5px] text-st-review">
              {cov.empty_sections.length} empty — not a task gap
            </div>
          )}
          {cov.open_high_fidelity > 0 && (
            <div className="mt-1.5 font-mono text-[10.5px] text-st-review">
              {cov.open_high_fidelity} open · needs a prototype (grill → prototype → grill)
            </div>
          )}
        </div>
        {cov.gaps.length > 0 && cov.status === "approved" && (
          <Button size="sm" onClick={fillGaps} disabled={busy}>
            <ListChecks size={13} />
            {busy ? "Creating…" : `Fill ${cov.gaps.length} gap${cov.gaps.length > 1 ? "s" : ""}`}
          </Button>
        )}
        {fillErr && (
          <div role="alert" data-testid="fill-gaps-error" className="max-w-[16rem] text-right font-mono text-[10.5px] text-st-review">
            {fillErr}
          </div>
        )}
        {cov.gaps.length > 0 && cov.status !== "approved" && (
          <div className="max-w-[16rem] text-right font-mono text-[10.5px] text-faint">
            Fill gaps after the grill earns approved — a {cov.status} is not a task list
          </div>
        )}
      </div>

      <div className="space-y-1.5">
        {cov.sections.map((s) => {
          const high = items.filter(
            (it) => s.item_ids.includes(it.id) && it.fidelity === "high" && it.status !== "done",
          );
          const open = protoOpen === s.section;
          return (
            <React.Fragment key={s.section}>
              <div
                className="flex items-center gap-2 rounded-[10px] border border-line-2 bg-surface-2 px-3 py-2"
              >
                <span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{s.section}</span>
                {s.open_high_fidelity > 0 && (
                  <button
                    onClick={() => setProtoOpen(open ? null : s.section)}
                    className={cn(
                      "rounded border px-1.5 py-px font-mono text-[9px] uppercase tracking-wide transition-colors",
                      open
                        ? "border-st-review text-st-review"
                        : "border-st-review/25 bg-st-review/10 text-st-review hover:border-st-review/40",
                    )}
                    title="High-fidelity work here needs a prototype — start the handoff"
                  >
                    {s.open_high_fidelity} proto
                  </button>
                )}
                {s.empty && (
                  <span className="rounded border border-st-review/30 px-1.5 py-px font-mono text-meta uppercase tracking-wide text-st-review">
                    empty
                  </span>
                )}
                {s.gap ? (
                  <span className="rounded border border-st-review/30 px-1.5 py-px font-mono text-meta uppercase tracking-wide text-st-review">
                    no tasks
                  </span>
                ) : (
                  <span className="font-mono text-[10.5px] text-muted">
                    {s.done}/{s.item_count} done
                  </span>
                )}
              </div>
              {open && (
                <div className="ml-4 space-y-2 border-l border-st-review/25 pl-3">
                  {high.map((it) => (
                    <PrototypeRow key={it.id} prdId={prdId} item={it} />
                  ))}
                  {high.length === 0 && (
                    <p className="text-[11.5px] text-faint">
                      No still-open high-fidelity item resolves to this section — the count
                      may be held by an item not yet linked here.
                    </p>
                  )}
                </div>
              )}
            </React.Fragment>
          );
        })}
        {cov.section_count === 0 && (
          <p className="text-body text-faint">No `##` sections in this PRD yet.</p>
        )}
      </div>
    </div>
  );
}

/** One high-fidelity item, one handoff: emit → paste → look → verdict → (confirm flip).
 *
 *  Generation stays OUTSIDE this app on purpose — the design tool is where screens are
 *  made; what the loop was missing was the context going over and the conclusion coming
 *  back, which are exactly the two calls here. The fidelity flip is a button the author
 *  presses, never something the verdict route does by itself. */
export function PrototypeRow({ prdId, item }: { prdId: string; item: Item }) {
  const qc = useQueryClient();
  const updateItem = useUpdateItem();
  const [pack, setPack] = React.useState<string | null>(null);
  const [copied, setCopied] = React.useState(false);
  const [file, setFile] = React.useState<File | null>(null);
  const [verdict, setVerdict] = React.useState("");
  const [result, setResult] = React.useState<PrototypeVerdictOut | null>(null);
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");

  async function emit() {
    setBusy(true);
    setErr("");
    try {
      const out = await api.prdPrototypeEmit(prdId, { item_id: item.id });
      setPack(out.prompt_pack);
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    if (!pack) return;
    try {
      await navigator.clipboard.writeText(pack);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setErr("clipboard blocked — select the text and copy manually");
    }
  }

  async function submitVerdict() {
    if (!file) {
      setErr("attach the screenshot you looked at — the verdict alone re-enters the grill, and the artifact URL is what makes it checkable");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      const att = await publicApi.uploadAttachment(file);
      if (!att) {
        setErr("screenshot upload failed (only png/jpeg/gif/webp are stored)");
        return;
      }
      const out = await api.prdPrototypeVerdict(prdId, {
        item_id: item.id,
        attachment_id: att.id,
        verdict,
      });
      setResult(out);
      setVerdict("");
      setFile(null);
      qc.invalidateQueries({ queryKey: ["prd-coverage", prdId] });
      qc.invalidateQueries({ queryKey: keys.items });
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setBusy(false);
    }
  }

  function confirmFlip() {
    if (!item.id) return;
    updateItem.mutate(
      { id: item.id, body: { fidelity: "low" } },
      {
        onSuccess: () => qc.invalidateQueries({ queryKey: ["prd-coverage", prdId] }),
        onError: (e) => setErr(String((e as Error).message || e)),
      },
    );
  }

  return (
    <div className="rounded-[10px] border border-line-2 bg-surface-2 p-2.5">
      <div className="flex items-center gap-2">
        <FlaskConical size={13} className="flex-none text-st-review" />
        <span className="min-w-0 flex-1 truncate text-body text-fg-2">{item.title}</span>
        <span className="font-mono text-[10px] text-faint">{item.id}</span>
      </div>
      {pack === null ? (
        <div className="mt-2">
          <Button size="sm" variant="outline" onClick={emit} disabled={busy}>
            {busy ? "Preparing…" : "Prototype this"}
          </Button>
        </div>
      ) : (
        <div className="mt-2 space-y-2">
          <div className="text-[11.5px] text-muted">
            Paste into the design tool — one prompt, one screen:
          </div>
          <div className="relative">
            <pre className="max-h-40 overflow-auto rounded-lg border border-line-2 bg-surface-2 p-2 font-mono text-[10.5px] leading-relaxed text-muted">
              {pack}
            </pre>
            <button
              onClick={copy}
              className="absolute right-1.5 top-1.5 rounded border border-control bg-surface p-1 text-faint hover:text-fg"
              title="Copy the prompt-pack"
            >
              {copied ? <Check size={12} className="text-st-done" /> : <Copy size={12} />}
            </button>
          </div>
          {result === null ? (
            <div className="space-y-2">
              <div className="text-[11.5px] text-muted">
                Looked at it? Bring the verdict back:
              </div>
              <input
                type="file"
                accept="image/png,image/jpeg,image/gif,image/webp"
                onChange={(e) => setFile(e.target.files?.[0] ?? null)}
                className="block w-full font-mono text-[10.5px] text-faint file:mr-2 file:rounded file:border file:border-control file:bg-surface-4 file:px-2 file:py-1 file:text-[10.5px]"
              />
              <textarea
                value={verdict}
                onChange={(e) => setVerdict(e.target.value)}
                rows={2}
                placeholder="What the prototype settled, in words — this text is what the grill grades"
                className="w-full rounded-lg border border-control bg-surface-2 p-2 text-[12px] text-fg-2 outline-none placeholder:text-faint focus:border-control-hover"
              />
              <Button size="sm" onClick={submitVerdict} disabled={busy}>
                {busy ? "Carrying…" : "Send verdict to grill"}
              </Button>
            </div>
          ) : (
            <div className="space-y-1.5 rounded-lg border border-[rgba(95,208,122,0.25)] bg-[rgba(95,208,122,0.06)] p-2">
              <div className="text-[11.5px] text-st-done">
                Verdict recorded (grill turn #{result.turn_seq}) · screenshot on the item.
              </div>
              {result.fidelity_proposal && item.fidelity === "high" && (
                <div className="flex items-center gap-2">
                  <span className="text-[11.5px] text-muted">
                    Settled in words now? Drop the prototype flag — your call, never automatic.
                  </span>
                  <Button size="sm" variant="outline" onClick={confirmFlip} disabled={updateItem.isPending}>
                    Set fidelity low
                  </Button>
                </div>
              )}
              <div className="text-[10.5px] text-faint">
                The next grill round grades this verdict against the open question — nothing is
                approved by this button alone.
              </div>
            </div>
          )}
        </div>
      )}
      {err && <p className="mt-1.5 text-small text-st-blocked">{err}</p>}
    </div>
  );
}

import * as React from "react";
import { Link, useNavigate } from "react-router-dom";

import { PlannerEmpty, PlannerError, PrdListSkeleton } from "@/components/planner/PlannerStates";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { Button, buttonVariants } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import type {
  SpecLibrary,
  SpecLibraryDocument,
  SpecLibraryIdea,
  SpecLibraryOtherDocument,
  SpecLibraryPrd,
  SpecLibrarySpec,
  SpecScreen,
  SyncReport,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { api } from "@/lib/api";
import { keys, useSpecCauses, useSpecDesignSummary, useSpecLibrary, useSyncStorage } from "@/lib/queries";
import { useQueryClient } from "@tanstack/react-query";

import { HOW_IT_WORKS, THINKING, newDiagramBody, slugOf } from "./diagramTypes";

import type { ConflictRecordState } from "./ConflictRecordView";
import { PRD_STATUS_ORDER, prdStatusMeta } from "./meta";
import { HashChip, PREAMBLE_PURPOSE, PROMPT_WORD, useCanWriteProject } from "./SpecReaderView";
import { PublicationPanel } from "./PublicationPanel";
import { SpecSearch } from "./SpecSearch";
import { DesignSummary, UndecidedCauses } from "./SpecEvidence";
import { rowSyncMeta, SyncStoragePanel } from "./SyncStoragePanel";

/**
 * Specs library (GRPH-1318 / GRPH-P66). One list of the project's PRDs, its preamble, and
 * the design set's constraints and screen prompts. The text filter narrows that loaded
 * list by id and title. Selecting a row stays on this page, marks the row selected, and
 * opens the detail beside it. Open leaves for the reader; a PRD row carries its own Open,
 * so reading a spec is one click. A conflict row's only Open is Open conflict.
 *
 * GRPH-2156: the PRD list has a header row and a named sort. The server lists PRDs by last
 * update, newest first (`prds.list_prds`), and that is the default order, said in the header.
 * One hash shows when the baseline equals the live body; both, marked changed, when they differ.
 *
 * GRPH-2999: reference documents and link contracts list under their own headings, each with
 * its count, and open in the Spec reader. A PRD row with reference documents says how many.
 *
 * GRPH-3000: the search box under the filter searches the text of specs (`SpecSearch`).
 *
 * GRPH-3257: ideas (system specs with no PRD) list under their own heading, apart from
 * system specs. Agents never build from an idea.
 */

/** The selected row's highlight. Shared by every row so the panel's subject is never in doubt. */
const SELECTED_ROW = "border-accent bg-surface-3 ring-1 ring-accent";

/** Diagram types that can become a spec, and those that are always ideas (GRPH-3262). */
const SPEC_TYPES = ["user-flow", "auth-flow", "logic-flow", "architecture", "data-model"];
const IDEA_TYPES = ["mind-map", "freeform"];

type Tab = "documents" | "diagrams";

type PrdSort = "updated" | "id";

const SORT_LABEL: Record<PrdSort, string> = {
  updated: "Last updated, newest first",
  id: "ID, ascending",
};

function sortPrds(rows: SpecLibraryPrd[], sort: PrdSort): SpecLibraryPrd[] {
  // "updated" is the server's order (updated_at desc); only id re-sorts.
  if (sort === "updated") return rows;
  return [...rows].sort((a, b) => a.id.localeCompare(b.id, undefined, { numeric: true }));
}

type Selection =
  | { kind: "preamble" }
  | { kind: "prd"; id: string }
  | { kind: "constraints"; setId: string }
  | { kind: "screen"; setId: string; screen: string };

function hit(q: string, title: string, ids: string[]): boolean {
  if (!q) return true;
  const n = q.toLowerCase();
  return title.toLowerCase().includes(n) || ids.some((id) => id.toLowerCase().includes(n));
}

function promptWord(status: string): string {
  return PROMPT_WORD[status as SpecScreen["prompt"]] ?? status;
}

/** The sync report Open conflict hands to the conflict record. Prefer the live preview. */
function reportFor(id: string, row: SpecLibraryPrd | undefined, live: SyncReport | null): SyncReport {
  if (live && (live.conflicts.includes(id) || live.conflict_details?.some((c) => c.prd_id === id))) {
    return live;
  }
  const fact = row?.conflict;
  return {
    folder: live?.folder ?? "",
    prds_dir: live?.prds_dir ?? "",
    exported: [],
    imported: [],
    updated_db: [],
    updated_file: [],
    conflicts: [id],
    conflict_details: fact
      ? [{
          prd_id: id,
          status: row?.status ?? "",
          ledger_hash: fact.ledger_hash,
          file_hash: fact.file_hash,
          file_name: fact.file_name,
          byte_length: fact.byte_length,
          path: fact.path,
        }]
      : [],
    export_status: live?.export_status ?? "ok",
    in_sync: live?.in_sync ?? 0,
    read_failures: live?.read_failures ?? [],
  };
}

function ConflictCount({ ids, onReport }: { ids: string[]; onReport: (id: string) => SyncReport }) {
  if (ids.length === 0) return null;
  const label = ids.length === 1 ? "1 conflict" : `${ids.length} conflicts`;
  if (ids.length === 1) {
    const id = ids[0];
    const state: ConflictRecordState = { report: onReport(id) };
    return (
      <Link
        to={`/prds/conflict/${id}`}
        state={state}
        data-testid="conflict-count"
        className="font-mono text-[12px] text-danger underline-offset-2 hover:underline"
      >
        {label}
      </Link>
    );
  }
  return (
    <span data-testid="conflict-count" className="font-mono text-[12px] text-danger">
      {label}
    </span>
  );
}

export function SpecsLibraryView() {
  const { activeId } = useProjectCtx();
  const lib = useSpecLibrary(activeId);
  const sync = useSyncStorage(activeId);
  const navigate = useNavigate();
  const [filter, setFilter] = React.useState("");
  const [status, setStatus] = React.useState<string>("all");
  const [selected, setSelected] = React.useState<Selection | null>(null);
  const [sort, setSort] = React.useState<PrdSort>("updated");
  const [tab, setTab] = React.useState<Tab>("documents");
  const data = lib.data;

  function openConflict(id: string) {
    const row = data?.prds.find((p) => p.id === id);
    const state: ConflictRecordState = { report: reportFor(id, row, sync.data?.report ?? null) };
    navigate(`/prds/conflict/${id}`, { state });
  }

  const waiting = !activeId || lib.isLoading;

  let body: React.ReactNode;
  if (waiting) {
    body = <PrdListSkeleton rows={6} />;
  } else if (lib.isError || !data) {
    body = <PlannerError title="Specs unavailable" onRetry={() => lib.refetch()} />;
  } else if (
    data.prds.length === 0 &&
    data.preamble == null &&
    data.documents.length === 0 &&
    (data.documents_other ?? []).length === 0 &&
    (data.ideas ?? []).length === 0 &&
    (data.specs ?? []).length === 0
  ) {
    body = (
      <PlannerEmpty
        title="No specs yet"
        description="PRDs, the preamble, design-set documents, ideas, reference documents and contracts will list here."
        action={
          <Link to="/prds/new" className={cn(buttonVariants({ size: "sm" }))}>
            New PRD
          </Link>
        }
      />
    );
  } else {
    body = (
      <LibraryBody
        data={data}
        tab={tab}
        filter={filter}
        status={status}
        selected={selected}
        onSelect={setSelected}
        sort={sort}
        onSort={setSort}
        onOpenConflict={openConflict}
      />
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto" data-testid="specs-library">
      <PlaceHeader
        viewName="Specs"
        purpose="PRDs, the preamble, design-set documents, ideas, reference documents and contracts. The filter narrows this list by id and title; the status chips narrow the PRDs; the search box searches their text."
        action={
          <div className="flex items-center gap-3">
            {data && (
              <ConflictCount
                ids={data.conflict_ids}
                onReport={(id) => reportFor(id, data.prds.find((p) => p.id === id), sync.data?.report ?? null)}
              />
            )}
            <Link to="/prds/new" className={cn(buttonVariants({ size: "sm" }))}>
              New PRD
            </Link>
          </div>
        }
      />
      <div role="tablist" aria-label="Specs sections" className="flex gap-1.5 border-b border-line px-5 pt-2">
        {(["documents", "diagrams"] as Tab[]).map((t) => (
          <button
            key={t}
            type="button"
            role="tab"
            aria-selected={tab === t}
            onClick={() => setTab(t)}
            className={cn(
              "rounded-t-[7px] border border-b-0 px-3 py-1 text-[12px]",
              tab === t ? "border-control-hover bg-surface-4 text-fg" : "border-transparent text-muted hover:text-fg-2",
            )}
          >
            {t === "documents" ? "Documents" : "Diagrams"}
          </button>
        ))}
      </div>
      <div className="border-b border-line px-5 py-2.5">
        <Input
          aria-label="Filter specs by id or title"
          placeholder="Filter by id or title"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
        {data && data.prds.length > 0 && tab === "documents" && (
          <StatusChips prds={data.prds} value={status} onChange={setStatus} />
        )}
        {activeId && (
          <div className="mt-2.5">
            <SpecSearch projectId={activeId} />
          </div>
        )}
      </div>
      <div className="min-h-[24rem] flex-1 overflow-y-auto">
        {body}
        {activeId && !lib.isLoading && (
          <SyncStoragePanel
            projectId={activeId}
            data={sync.data}
            isLoading={sync.isLoading}
            isError={sync.isError}
            onRetry={() => sync.refetch()}
          />
        )}
        {activeId && !lib.isLoading && (
          <PublicationPanel
            projectId={activeId}
            data={sync.data}
            isLoading={sync.isLoading}
            isError={sync.isError}
          />
        )}
      </div>
    </div>
  );
}

function LibraryBody({
  data,
  tab,
  filter,
  status = "all",
  selected,
  onSelect,
  sort,
  onSort,
  onOpenConflict,
}: {
  data: SpecLibrary;
  tab: Tab;
  filter: string;
  status?: string;
  selected: Selection | null;
  onSelect: (s: Selection) => void;
  sort: PrdSort;
  onSort: (s: PrdSort) => void;
  onOpenConflict: (id: string) => void;
}) {
  const { activeId } = useProjectCtx();
  const canWrite = useCanWriteProject(activeId);
  const q = filter.trim();
  if (tab === "diagrams") return <DiagramsPanel data={data} q={q} canWrite={!!canWrite} />;
  const preambleHit = data.preamble != null && hit(q, data.preamble.title, [data.preamble.id]);
  const showPreambleAbsence = data.preamble == null && !q;
  const prds = sortPrds(
    data.prds.filter((p) => (status === "all" || p.status === status) && hit(q, p.title, [p.id])),
    sort,
  );
  const constraints = data.documents.filter(
    (d) => d.kind === "constraints" && hit(q, d.title, [d.set_id, d.prd_id]),
  );
  const screens = data.documents.filter(
    (d) => d.kind === "screen" && hit(q, d.title, [d.set_id, d.prd_id, d.screen]),
  );
  const others = data.documents_other ?? [];
  const references = others.filter((d) => d.kind === "reference" && hit(q, d.title, [d.id, d.prd_id ?? ""]));
  const contracts = others.filter(
    (d) => d.kind === "contract" && hit(q, d.title, [d.id, d.link_id, d.from_project_id, d.to_project_id]),
  );
  // Counted from the whole list, not the filtered one: a PRD's references are a fact of the PRD.
  const refsByPrd = new Map<string, number>();
  for (const d of others) {
    if (d.kind === "reference" && d.prd_id) refsByPrd.set(d.prd_id, (refsByPrd.get(d.prd_id) ?? 0) + 1);
  }
  const any =
    preambleHit ||
    showPreambleAbsence ||
    prds.length > 0 ||
    constraints.length > 0 ||
    screens.length > 0 ||
    references.length > 0 ||
    contracts.length > 0;

  return (
    <div className="grid items-start gap-4 p-4 lg:grid-cols-[minmax(0,1fr)_minmax(280px,360px)]">
      <div className="space-y-5">
        {!any && <p className="text-body text-muted">No specs match this filter.</p>}
        {(preambleHit || showPreambleAbsence) && (
          <Group heading="Preamble">
            {showPreambleAbsence ? (
              <div className="space-y-1.5" data-testid="no-preamble">
                <p className="text-body text-muted">No preamble in this project.</p>
                {/* Only a person who may write is offered the first one (GRPH-3157). */}
                {canWrite && (
                  <>
                    <p className="text-small text-muted">{PREAMBLE_PURPOSE}</p>
                    <Link to="/prds/preamble" className={buttonVariants({ variant: "outline", size: "sm" })} data-testid="preamble-write-link">
                      Write the preamble
                    </Link>
                  </>
                )}
              </div>
            ) : data.preamble ? (
              <RowButton
                testId="spec-row-preamble"
                pressed={selected?.kind === "preamble"}
                onClick={() => onSelect({ kind: "preamble" })}
              >
                <Id title={data.preamble.id} />
                <Title>{data.preamble.title}</Title>
                <span className="font-mono text-[10px] text-muted-2">v{data.preamble.version}</span>
                <HashChip label="hash" hash={data.preamble.content_hash} />
              </RowButton>
            ) : null}
          </Group>
        )}
        {prds.length > 0 && (
          <Group heading="PRDs">
            <PrdSortControl sort={sort} onSort={onSort} />
            <div role="grid" aria-label="PRDs" aria-rowcount={prds.length + 1} className="space-y-1.5">
              <PrdHeader sort={sort} />
              {prds.map((p) => (
                <PrdRow
                  key={p.id}
                  prd={p}
                  references={refsByPrd.get(p.id) ?? 0}
                  selected={selected?.kind === "prd" && selected.id === p.id}
                  onSelect={() => onSelect({ kind: "prd", id: p.id })}
                  onOpenConflict={onOpenConflict}
                />
              ))}
            </div>
          </Group>
        )}
        {(data.remote_prds ?? []).length > 0 && (
          <Group heading="From other deployments (read-only)">
            <ul className="space-y-1.5">
              {(data.remote_prds ?? []).map((r) => (
                <li
                  key={r.id}
                  data-testid={`spec-row-remote-${r.id}`}
                  className="flex items-center gap-2 rounded-md border border-border px-3 py-2 text-sm"
                >
                  <Id title={r.id} />
                  <Title>{r.title}</Title>
                  <span className="font-mono text-[10px] text-muted-2">home: {r.home || "unknown"}</span>
                  <span className="font-mono text-[10px] text-muted-2">{r.version.slice(0, 8)}</span>
                </li>
              ))}
            </ul>
          </Group>
        )}
        {constraints.length > 0 && (
          <Group heading="Set constraints">
            <ul className="space-y-1.5">
              {constraints.map((d) => (
                <li key={d.set_id}>
                  <DocRow
                    doc={d}
                    pressed={selected?.kind === "constraints" && selected.setId === d.set_id}
                    onSelect={() => onSelect({ kind: "constraints", setId: d.set_id })}
                  />
                </li>
              ))}
            </ul>
          </Group>
        )}
        {screens.length > 0 && (
          <Group heading="Screen prompts">
            <ul className="space-y-1.5">
              {screens.map((d) => (
                <li key={`${d.set_id}:${d.screen}`}>
                  <DocRow
                    doc={d}
                    pressed={selected?.kind === "screen" && selected.setId === d.set_id && selected.screen === d.screen}
                    onSelect={() => onSelect({ kind: "screen", setId: d.set_id, screen: d.screen })}
                  />
                </li>
              ))}
            </ul>
          </Group>
        )}
        {references.length > 0 && (
          <Group heading="Reference documents" count={references.length}>
            <ul className="space-y-1.5">
              {references.map((d) => (
                <li key={d.id}>
                  <OtherRow doc={d} />
                </li>
              ))}
            </ul>
          </Group>
        )}
        {contracts.length > 0 && (
          <Group heading="Contracts" count={contracts.length}>
            <ul className="space-y-1.5">
              {contracts.map((d) => (
                <li key={d.kind === "contract" ? d.link_id : d.id}>
                  <OtherRow doc={d} />
                </li>
              ))}
            </ul>
          </Group>
        )}
      </div>
      <Detail data={data} selected={selected} onOpenConflict={onOpenConflict} />
    </div>
  );
}

/** The Diagrams tab (GRPH-3271): system specs with their live and newer versions, then ideas
 *  under their own heading, narrowed by a row of type filters with a count each. */
function DiagramsPanel({ data, q, canWrite }: { data: SpecLibrary; q: string; canWrite: boolean }) {
  const [type, setType] = React.useState("all");
  const { activeId } = useProjectCtx();
  const summary = useSpecDesignSummary(activeId);
  const causes = useSpecCauses(activeId);
  const todo = new Map((summary.data?.specs ?? []).map((x) => [x.slug, x]));
  const allSpecs = data.specs ?? [];
  const allIdeas = data.ideas ?? [];
  const typeOf = (t?: string) => t || "freeform";
  const has = (d: { diagram_type?: string; diagram_types?: string[] }, t: string) =>
    t === "all" || (d.diagram_types?.length ? d.diagram_types : [typeOf(d.diagram_type)]).includes(t);
  const count = (t: string) => [...allSpecs, ...allIdeas].filter((d) => has(d, t)).length;
  const ok = (d: { title: string; slug: string; diagram_type?: string; diagram_types?: string[] }) =>
    has(d, type) && hit(q, d.title, [d.slug]);
  const specs = allSpecs.filter(ok);
  const ideas = allIdeas.filter(ok);
  const chip = (t: string) => (
    <button
      key={t}
      type="button"
      aria-pressed={type === t}
      onClick={() => setType(t)}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-[7px] border px-2.5 py-1 text-[12px]",
        type === t ? "border-control-hover bg-surface-4 text-fg" : "border-control bg-surface-2 text-muted hover:text-fg-2",
      )}
    >
      {t === "all" ? "All" : t}
      <span className="font-mono text-meta text-faint">{count(t)}</span>
    </button>
  );
  return (
    <div className="space-y-5 p-4" data-testid="diagrams-tab">
      {canWrite && <NewDiagram />}
      {(data.specs ?? []).some((d) => d.live) && <DesignSummary query={summary} />}
      {(data.specs ?? []).some((d) => d.live) && <UndecidedCauses query={causes} />}
      <div className="space-y-1.5" role="group" aria-label="Filter diagrams by type">
        <div className="flex flex-wrap items-center gap-1.5">
          {chip("all")}
          <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Can become a spec</span>
          {SPEC_TYPES.map(chip)}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Always ideas</span>
          {IDEA_TYPES.map(chip)}
        </div>
      </div>
      {specs.length === 0 && ideas.length === 0 && (
        <p className="text-body text-muted">No diagrams match this filter.</p>
      )}
      {specs.length > 0 && (
        <Group heading="System specs" count={specs.length}>
          <ul className="space-y-1.5">
            {specs.map((d) => (
              <li key={d.slug}>
                <SpecRow doc={d} todo={d.live ? todo.get(d.slug) : undefined} />
              </li>
            ))}
          </ul>
        </Group>
      )}
      {ideas.length > 0 && (
        <Group heading="Ideas" count={ideas.length}>
          <p className="mb-1.5 text-small text-muted">Agents never build from an idea.</p>
          <ul className="space-y-1.5">
            {ideas.map((d) => (
              <li key={d.id}>
                <IdeaRow doc={d} />
              </li>
            ))}
          </ul>
        </Group>
      )}
    </div>
  );
}

/** A system spec: its live version, and any newer approved or draft version beside it. */
function SpecRow({ doc, todo }: { doc: SpecLibrarySpec; todo?: { todo_count: number; blocking: boolean } }) {
  const open = doc.live?.id ?? doc.newer[0]?.id;
  const body = (
    <>
      <Id title={doc.slug} />
      <Title>{doc.title}</Title>
      <span className="font-mono text-[10px] text-muted-2">{doc.diagram_type || "freeform"}</span>
      <span className="font-mono text-[10.5px] text-muted">
        {doc.live ? `Live v${doc.live.spec_version}` : "Not live yet"}
      </span>
      {todo && (
        <span className="text-small text-muted" data-testid={`spec-todo-${doc.slug}`}>
          {todo.todo_count === 0 ? "Nothing to do" : todo.todo_count === 1 ? "1 thing to do" : `${todo.todo_count} things to do`}
          {todo.blocking ? ", some blocking" : ""}
        </span>
      )}
      {doc.newer.map((n) => (
        <span key={n.id} className="font-mono text-[10.5px] text-muted-2">
          {n.status === "approved" ? "Approved" : "Draft"} v{n.spec_version}
        </span>
      ))}
    </>
  );
  const cls = "flex w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-[12px] border border-control bg-surface-2 px-3 py-2 text-left hover:border-control-hover";
  return open ? (
    <Link to={`/prds/documents/${encodeURIComponent(open)}`} data-testid={`spec-row-spec-${doc.slug}`} className={cls}>
      {body}
    </Link>
  ) : (
    <div data-testid={`spec-row-spec-${doc.slug}`} className={cls}>{body}</div>
  );
}

/** The PRD status filter (GRPH-3002). It narrows the PRD list only: the preamble, design-set
 *  documents, references and contracts carry statuses of their own kind, not a PRD's. */
function StatusChips({
  prds,
  value,
  onChange,
}: {
  prds: SpecLibraryPrd[];
  value: string;
  onChange: (s: string) => void;
}) {
  const count = (st: string) => prds.filter((p) => st === "all" || p.status === st).length;
  return (
    <div className="mt-2 flex flex-wrap gap-1.5" role="group" aria-label="Filter PRDs by status">
      {["all", ...PRD_STATUS_ORDER].map((st) => (
        <button
          key={st}
          type="button"
          aria-pressed={value === st}
          onClick={() => onChange(st)}
          className={cn(
            "inline-flex items-center gap-1.5 rounded-[7px] border px-2.5 py-1 text-[12px] transition-colors",
            value === st
              ? "border-control-hover bg-surface-4 text-fg"
              : "border-control bg-surface-2 text-muted hover:text-fg-2",
          )}
        >
          {st !== "all" && (
            <span className="h-1.5 w-1.5 rounded-full" style={{ background: prdStatusMeta(st).color }} />
          )}
          {st === "all" ? "All" : prdStatusMeta(st).label}
          <span className="font-mono text-meta text-faint">{count(st)}</span>
        </button>
      ))}
    </div>
  );
}

function Group({ heading, count, children }: { heading: string; count?: number; children: React.ReactNode }) {
  const id = `specs-group-${heading.replace(/\s+/g, "-").toLowerCase()}`;
  return (
    <section aria-labelledby={id}>
      <h2 id={id} className="mb-1.5 font-mono text-[10px] uppercase tracking-wide text-faint">
        {heading}
        {count != null && (
          <span data-testid={`${id}-count`} className="ml-1.5 text-muted-2">
            {count}
          </span>
        )}
      </h2>
      {children}
    </section>
  );
}

function RowButton({
  testId,
  pressed,
  onClick,
  children,
}: {
  testId: string;
  pressed: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      data-testid={testId}
      aria-pressed={pressed}
      onClick={onClick}
      className={cn(
        "flex w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-[12px] border px-3 py-2 text-left",
        pressed ? SELECTED_ROW : "border-control bg-surface-2 hover:border-control-hover",
      )}
    >
      {children}
    </button>
  );
}

function Id({ title }: { title: string }) {
  return <span className="font-mono text-small text-faint">{title}</span>;
}

function Title({ children }: { children: React.ReactNode }) {
  return <span className="min-w-0 flex-1 truncate text-[13.5px] text-fg-2">{children}</span>;
}

/**
 * The PRD columns, shared by the header and every row so they line up (GRPH-3646): every
 * column but the title is a fixed width, so no row sizes one from its own content and the
 * title takes what is left. Below 768px each row is a small card instead (the header is
 * hidden): ID, status and Open; the title, which wraps; then version, hash and sync.
 */
const PRD_COLS =
  "grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-x-2 gap-y-1.5 " +
  "md:grid-cols-[5rem_minmax(0,1fr)_3rem_9rem_5rem_6rem_3rem] md:gap-y-0";
const CELL_ID = "max-md:col-start-1 max-md:row-start-1";
const CELL_STATUS = "max-md:col-start-2 max-md:row-start-1";
const CELL_OPEN = "max-md:col-start-3 max-md:row-start-1";
const CELL_TITLE = "max-md:col-span-3 max-md:row-start-2";
const CELL_VERSION = "max-md:col-start-1 max-md:row-start-3";
const CELL_HASH = "max-md:col-start-2 max-md:row-start-3";
const CELL_SYNC = "max-md:col-start-3 max-md:row-start-3";

function PrdSortControl({ sort, onSort }: { sort: PrdSort; onSort: (s: PrdSort) => void }) {
  const next: PrdSort = sort === "updated" ? "id" : "updated";
  return (
    <div className="mb-1 flex justify-end">
      <button
        type="button"
        data-testid="prd-sort"
        aria-label={`Sorted by ${SORT_LABEL[sort]}. Sort by ${SORT_LABEL[next]}`}
        onClick={() => onSort(next)}
        className="whitespace-nowrap rounded px-1 font-mono text-[10px] text-muted hover:text-fg-2"
      >
        Sorted by {SORT_LABEL[sort]} {sort === "updated" ? "\u2193" : "\u2191"}
      </button>
    </div>
  );
}

function PrdHeader({ sort }: { sort: PrdSort }) {
  return (
    <div
      role="row"
      data-testid="prd-header"
      className={cn(PRD_COLS, "px-3 pb-0.5 font-mono text-[10px] uppercase tracking-wide text-faint max-md:hidden")}
    >
      <span role="columnheader" aria-sort={sort === "id" ? "ascending" : "none"}>
        ID
      </span>
      <span role="columnheader">Title</span>
      <span role="columnheader">Ver</span>
      <span role="columnheader">Hash</span>
      <span role="columnheader">Status</span>
      <span role="columnheader">Sync</span>
      <span role="columnheader">
        <span className="sr-only">Open</span>
      </span>
    </div>
  );
}

/** One hash when the baseline is the live body; both, marked changed, when they differ. */
function PrdHashes({ prd }: { prd: SpecLibraryPrd }) {
  if (!prd.baseline_hash) {
    return (
      <span className="flex flex-col items-start gap-y-0.5">
        <HashChip label="live" hash={prd.content_hash} />
        <span data-testid="no-baseline" className="font-mono text-[10.5px] text-faint">
          no baseline
        </span>
      </span>
    );
  }
  if (prd.baseline_hash === prd.content_hash) {
    return <HashChip label="baseline" hash={prd.baseline_hash} />;
  }
  return (
    <span className="flex flex-col items-start gap-y-0.5">
      <HashChip label="baseline" hash={prd.baseline_hash} />
      <HashChip label="live" hash={prd.content_hash} />
      <span data-testid="hash-changed" className="font-mono text-[10px] uppercase tracking-wide text-st-review">
        changed
      </span>
    </span>
  );
}

function PrdRow({
  prd,
  references,
  selected,
  onSelect,
  onOpenConflict,
}: {
  prd: SpecLibraryPrd;
  references: number;
  selected: boolean;
  onSelect: () => void;
  onOpenConflict: (id: string) => void;
}) {
  const meta = prdStatusMeta(prd.status);
  const sync = rowSyncMeta(prd.sync_state);
  const conflict = prd.sync_state === "conflict";
  return (
    <div
      role="row"
      tabIndex={0}
      data-testid={`spec-row-prd-${prd.id}`}
      aria-selected={selected}
      onClick={onSelect}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect();
        }
      }}
      className={cn(
        PRD_COLS,
        "cursor-pointer rounded-[12px] border px-3 py-2 text-left",
        selected ? SELECTED_ROW : "border-control bg-surface-2 hover:border-control-hover",
      )}
    >
      <span role="gridcell" className={CELL_ID}>
        <Id title={prd.id} />
      </span>
      <span role="gridcell" className={cn("min-w-0 text-[13.5px] text-fg-2 md:truncate", CELL_TITLE)}>
        {prd.title}
        {references > 0 && (
          <span data-testid={`row-refs-${prd.id}`} className="ml-2 font-mono text-[10px] text-muted-2">
            {references} {references === 1 ? "reference" : "references"}
          </span>
        )}
      </span>
      <span role="gridcell" className={cn("font-mono text-[10px] text-muted-2", CELL_VERSION)}>
        {prd.version}
      </span>
      <span role="gridcell" className={cn("min-w-0", CELL_HASH)}>
        <PrdHashes prd={prd} />
      </span>
      <span role="gridcell" className={cn("font-mono text-[10px] uppercase tracking-wide", CELL_STATUS)} style={{ color: meta.color }}>
        {meta.label}
      </span>
      <span role="gridcell" data-testid={`row-sync-${prd.id}`} className={cn("font-mono text-[10px] max-md:text-right", sync.className, CELL_SYNC)}>
        {sync.label}
      </span>
      <span role="gridcell" className={cn("text-right", CELL_OPEN)}>
        {conflict ? (
          <button
            type="button"
            data-testid={`spec-row-open-${prd.id}`}
            onClick={(e) => {
              e.stopPropagation();
              onOpenConflict(prd.id);
            }}
            className="font-mono text-small text-danger underline-offset-2 hover:underline"
          >
            Conflict
          </button>
        ) : (
          <Link
            to={`/prds/${prd.id}`}
            data-testid={`spec-row-open-${prd.id}`}
            aria-label={`Open ${prd.id}`}
            onClick={(e) => e.stopPropagation()}
            className="font-mono text-small text-accent underline-offset-2 hover:underline"
          >
            Open
          </Link>
        )}
      </span>
    </div>
  );
}

function DocRow({ doc, pressed, onSelect }: { doc: SpecLibraryDocument; pressed: boolean; onSelect: () => void }) {
  const testId = doc.kind === "screen" ? `spec-row-screen-${doc.set_id}-${doc.screen}` : `spec-row-constraints-${doc.set_id}`;
  const word = doc.kind === "screen" ? promptWord(doc.status) : doc.status;
  return (
    <RowButton testId={testId} pressed={pressed} onClick={onSelect}>
      <Id title={doc.set_id} />
      <Title>{doc.title}</Title>
      <span className="font-mono text-[10px] text-faint">{doc.prd_id}</span>
      <span className="font-mono text-[10.5px] text-muted">{word}</span>
      {doc.hash ? <HashChip label="hash" hash={doc.hash} /> : <span className="font-mono text-[10.5px] text-faint">no hash yet</span>}
    </RowButton>
  );
}

/** An idea: dashed outline and the word Idea, so it is never read as a spec (GRPH-3257). */
function IdeaRow({ doc }: { doc: SpecLibraryIdea }) {
  return (
    <Link
      to={`/prds/documents/${encodeURIComponent(doc.id)}`}
      data-testid={`spec-row-idea-${doc.slug}`}
      className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-[12px] border border-dashed border-control bg-surface-2 px-3 py-2 text-left hover:border-control-hover"
    >
      <span className="font-mono text-[10px] uppercase tracking-wide text-muted">Idea</span>
      <Id title={doc.slug} />
      <Title>{doc.title}</Title>
      <span className="font-mono text-[10px] text-muted-2">{doc.diagram_type || "freeform"}</span>
      <span className="font-mono text-[10px] text-muted-2">v{doc.version}</span>
      <HashChip label="hash" hash={doc.content_hash} />
    </Link>
  );
}

/** A reference document or a contract. The row opens the read-only Spec reader (GRPH-2998). */
function OtherRow({ doc }: { doc: SpecLibraryOtherDocument }) {
  const contract = doc.kind === "contract";
  const to = contract ? `/prds/contracts/${encodeURIComponent(doc.link_id)}` : `/prds/documents/${encodeURIComponent(doc.id)}`;
  return (
    <Link
      to={to}
      data-testid={contract ? `spec-row-contract-${doc.link_id}` : `spec-row-reference-${doc.id}`}
      className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-[12px] border border-control bg-surface-2 px-3 py-2 text-left hover:border-control-hover"
    >
      <Id title={contract ? doc.link_id : doc.id} />
      <Title>{doc.title}</Title>
      {contract ? (
        <span className="font-mono text-[10px] text-faint">
          {doc.from_project_id} → {doc.to_project_id} · {doc.owner ? "owned here" : "owned by the other end"}
        </span>
      ) : (
        doc.prd_id && <span className="font-mono text-[10px] text-faint">{doc.prd_id}</span>
      )}
      <span className="font-mono text-[10px] text-muted-2">v{doc.version}</span>
      <HashChip label="hash" hash={doc.content_hash} />
    </Link>
  );
}

function Detail({
  data,
  selected,
  onOpenConflict,
}: {
  data: SpecLibrary;
  selected: Selection | null;
  onOpenConflict: (id: string) => void;
}) {
  const navigate = useNavigate();
  const prd = selected?.kind === "prd" ? data.prds.find((p) => p.id === selected.id) : undefined;
  const doc =
    selected?.kind === "constraints"
      ? data.documents.find((d) => d.kind === "constraints" && d.set_id === selected.setId)
      : selected?.kind === "screen"
        ? data.documents.find((d) => d.kind === "screen" && d.set_id === selected.setId && d.screen === selected.screen)
        : undefined;

  let content: React.ReactNode = (
    <p className="text-body text-muted" data-testid="spec-detail-empty">
      Select a spec to see its status, hash, and sync.
    </p>
  );
  if (selected?.kind === "preamble" && data.preamble) {
    const pre = data.preamble;
    content = (
      <>
        <Kind>Preamble</Kind>
        <h2 className="text-[15px] font-semibold text-fg">{pre.title}</h2>
        <Fact label="Version" value={`v${pre.version}`} />
        <div className="mt-2">
          <HashChip label="hash" hash={pre.content_hash} />
        </div>
        <OpenButton onClick={() => navigate("/prds/preamble")}>Open</OpenButton>
      </>
    );
  } else if (prd) {
    const meta = prdStatusMeta(prd.status);
    const sync = rowSyncMeta(prd.sync_state);
    const conflict = prd.sync_state === "conflict";
    content = (
      <>
        <Kind>PRD</Kind>
        <h2 className="text-[15px] font-semibold text-fg">{prd.title}</h2>
        <p className="font-mono text-small text-faint">{prd.id}</p>
        <Fact label="Status" value={meta.label} />
        <Fact label="Version" value={prd.version} />
        <Fact label="Sync" value={sync.label} />
        <div className="mt-2 flex flex-wrap gap-2">
          <HashChip label="live" hash={prd.content_hash} />
          {prd.baseline_hash ? (
            <HashChip label="baseline" hash={prd.baseline_hash} />
          ) : (
            <span data-testid="no-baseline" className="font-mono text-[10.5px] text-faint">
              no baseline
            </span>
          )}
        </div>
        {conflict && (
          <div className="mt-3 space-y-1" data-testid="conflict-detail">
            {prd.conflict && (
              <>
                <Fact label="Ledger hash" value={prd.conflict.ledger_hash} mono testId="conflict-ledger" />
                <Fact label="File hash" value={prd.conflict.file_hash} mono testId="conflict-file" />
                <Fact label="Path" value={prd.conflict.path} mono testId="conflict-path" />
              </>
            )}
            <p className="text-small text-muted" data-testid="conflict-note">
              An approved PRD takes no body from the folder.
            </p>
          </div>
        )}
        <OpenButton onClick={() => (conflict ? onOpenConflict(prd.id) : navigate(`/prds/${prd.id}`))}>
          {conflict ? "Open conflict" : "Open"}
        </OpenButton>
      </>
    );
  } else if (doc && selected?.kind === "constraints") {
    content = (
      <>
        <Kind>Set constraints</Kind>
        <h2 className="text-[15px] font-semibold text-fg">{doc.title}</h2>
        <p className="font-mono text-small text-faint">{doc.set_id} · {doc.prd_id}</p>
        <Fact label="Status" value={doc.status} />
        <Fact label="Set" value={doc.set_status} />
        {doc.hash && (
          <div className="mt-2">
            <HashChip label="hash" hash={doc.hash} />
          </div>
        )}
        <OpenButton onClick={() => navigate(`/prds/constraints/${doc.set_id}`)}>Open</OpenButton>
      </>
    );
  } else if (doc && selected?.kind === "screen") {
    content = (
      <>
        <Kind>Screen prompt</Kind>
        <h2 className="text-[15px] font-semibold text-fg">{doc.title}</h2>
        <p className="font-mono text-small text-faint">{doc.set_id} · {doc.prd_id}</p>
        <Fact label="Status" value={promptWord(doc.status)} />
        {doc.hash ? (
          <div className="mt-2">
            <HashChip label="hash" hash={doc.hash} />
          </div>
        ) : (
          <p className="mt-2 font-mono text-[10.5px] text-faint">no hash yet</p>
        )}
        <OpenButton onClick={() => navigate(`/prds/constraints/${doc.set_id}?screen=${encodeURIComponent(doc.screen)}`)}>
          Open
        </OpenButton>
      </>
    );
  }

  return (
    <aside data-testid="spec-detail" className="rounded-[12px] border border-line-2 bg-surface-2 p-4 lg:sticky lg:top-4">
      {content}
    </aside>
  );
}

function Kind({ children }: { children: React.ReactNode }) {
  return <div className="font-mono text-[10px] uppercase tracking-wide text-faint">{children}</div>;
}

function Fact({ label, value, mono, testId }: { label: string; value: string; mono?: boolean; testId?: string }) {
  return (
    <p className="mt-1 text-small text-muted">
      {label}{" "}
      <span data-testid={testId} className={mono ? "break-all font-mono text-[12px] text-fg-2" : "text-fg-2"}>
        {value}
      </span>
    </p>
  );
}

function OpenButton({ onClick, children }: { onClick: () => void; children: React.ReactNode }) {
  return (
    <Button type="button" size="sm" className="mt-4" data-testid="spec-open" onClick={onClick}>
      {children}
    </Button>
  );
}

/** "New diagram" (GRPH-3272): asks what the diagram is for, in two groups, then saves a new
 *  idea whose text carries the chosen type tag and opens it. */
function NewDiagram() {
  const { activeId } = useProjectCtx();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [open, setOpen] = React.useState(false);
  const [title, setTitle] = React.useState("");
  const [type, setType] = React.useState("user-flow");
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");
  async function create() {
    if (!activeId) return;
    const name = title.trim() || "New diagram";
    setBusy(true);
    setErr("");
    try {
      const out = await api.putIdea(activeId, { slug: slugOf(name), title: name, body: newDiagramBody(type, name), base: "", create: true });
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
      navigate(`/prds/documents/${out.id}`);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }
  if (!open) {
    return <Button size="sm" onClick={() => setOpen(true)}>New diagram</Button>;
  }
  const group = (label: string, types: { value: string; label: string }[]) => (
    <fieldset className="space-y-1">
      <legend className="text-small text-muted">{label}</legend>
      {types.map((t) => (
        <label key={t.value} className="flex items-center gap-2 text-body">
          <input type="radio" name="diagram-type" value={t.value} checked={type === t.value} onChange={() => setType(t.value)} />
          {t.label}
        </label>
      ))}
    </fieldset>
  );
  return (
    <div className="space-y-3 rounded-[10px] border border-control bg-surface-2 p-3" data-testid="new-diagram">
      <p className="text-body">What is this diagram for?</p>
      <Input aria-label="Diagram title" placeholder="Title" value={title} onChange={(e) => setTitle(e.target.value)} />
      <div className="grid gap-3 sm:grid-cols-2">
        {group("Describing how something works", HOW_IT_WORKS)}
        {group("Thinking something through", THINKING)}
      </div>
      {err && <p className="text-small text-st-blocked" data-testid="spec-error">{err}</p>}
      <div className="flex gap-2">
        <Button size="sm" onClick={create} disabled={busy}>{busy ? "Creating…" : "Create"}</Button>
        <Button size="sm" variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
      </div>
    </div>
  );
}

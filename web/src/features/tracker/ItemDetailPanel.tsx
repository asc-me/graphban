import { BadgeCheck, ExternalLink, FlaskConical, GitPullRequest, Radio } from "lucide-react";
import * as React from "react";

import { Avatar } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { TargetActivity } from "@/features/activity/TargetActivity";
import { AssistantPanel } from "@/features/assistant/AssistantPanel";
import { useHideDocsTrigger } from "@/features/docs/DocsReader";
import { LinkedCode } from "@/features/code/LinkedCode";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { Markdown } from "@/lib/markdown";
import { CHECK_COLOR, PR_STATE_COLOR } from "@/lib/meta";
import { useItem, useItems, useLinks, useProjectAreas, useShards, useUpdateItem } from "@/lib/queries";
import type { Fidelity, FiledFrom, Item, ItemKind, Reach, Status } from "@/lib/types";

import { AttemptInstructions } from "./AttemptInstructions";
import { BlockPieces, isBlock } from "./BlockPieces";
import { lineNeeds, SecurityChip } from "./LineBadges";
import { needsMergeRecord } from "./OwnerCloseDialog";
import { StatusMenu } from "./StatusMenu";

/** The three facts a filed item always shows, plus the take-back when it happened.
 *  Nulls are said, never dropped. `withdrawn` is absent until the linking project
 *  takes the filing back, so a missing flag is "still filed", not a quiet no. */
export function filedFromSentence(from: FiledFrom): string {
  const who = from.agent_id ? `agent ${from.agent_id}` : "a key with no agent";
  const waits = from.waiting_item_id
    ? `${from.waiting_item_id} waits on it`
    : "no item in the linking project waits on it";
  const base = `Filed from ${from.project_id} by ${who}; ${waits}`;
  return from.withdrawn ? `${base}; withdrawn before the linked project claimed it` : base;
}

export function ItemDetailPanel({
  item,
  open,
  onClose,
  onStatus,
  onRecordMerge,
}: {
  item: Item;
  open: boolean;
  onClose: () => void;
  onStatus: (s: Status) => void;
  /** Open owner-close to record a merge on a done item (GRPH-2582). */
  onRecordMerge?: () => void;
}) {
  const { activeId } = useProjectCtx();
  const { data: shards = [] } = useShards(activeId);
  const { data: links = [] } = useLinks(activeId);
  const { data: allItems = [] } = useItems(activeId);
  // The list row is lean (GRPH-1228); description, evidence and the bounce reason come from the detail read.
  const { data: detail } = useItem(item.id, open);
  const evidence = detail?.evidence ?? [];
  const updateItem = useUpdateItem();
  // The floating docs trigger would sit on the composer and timestamps (GRPH-2138).
  useHideDocsTrigger(open);
  const linked = shards.filter((s) => s.item_id === item.id);
  const setFidelity = (f: Fidelity) => updateItem.mutate({ id: item.id, body: { fidelity: f } });
  // A refused type change (a fix with no PRD or line) rolls back in useUpdateItem. Without
  // the reason here the select would snap back and say nothing (GRPH-3485).
  const [kindRefusal, setKindRefusal] = React.useState<string | null>(null);
  React.useEffect(() => setKindRefusal(null), [item.id]);
  const setKind = (k: ItemKind) => {
    setKindRefusal(null);
    updateItem.mutate(
      { id: item.id, body: { kind: k } },
      { onError: (err) => setKindRefusal(errorDetail(err, `Could not change the type of ${item.id}`)) },
    );
  };
  const setReach = (r: Reach) => updateItem.mutate({ id: item.id, body: { reach: r } });
  const projectAreas = useProjectAreas(item.project_id);
  const areaNames = (projectAreas.data?.areas ?? []).map((a) => a.name);
  // "" clears; either way it is a choice, so a later touchpoint change keeps it (GRPH-3486).
  const setArea = (a: string) => updateItem.mutate({ id: item.id, body: { area: a } });

  // A blocker may live in another project (GRPH-1063): its status rides on the link, since
  // `allItems` holds only this project's. One the viewer cannot read has no status and counts
  // as blocking — a hidden blocker must never read as done.
  const depLinks = links.filter((l) => l.type === "dependency" && l.a === item.id);
  const statusOf = (l: (typeof depLinks)[number]) =>
    allItems.find((i) => i.id === l.b)?.status ?? l.b_status ?? undefined;
  const deps = depLinks.map((l) => l.b);
  const dependents = links.filter((l) => l.type === "dependency" && l.b === item.id).map((l) => l.a);
  const blockedBy = depLinks.filter((l) => statusOf(l) !== "done").map((l) => l.b);
  const foundDuring = detail?.found_during ?? null;
  // The list row has no evidence (GRPH-1228). Offer the action only once the detail read
  // has arrived: an unread receipt must not look like "no merge recorded" (GRPH-2582).
  const canRecordMerge =
    !!onRecordMerge && !!detail && needsMergeRecord({ ...item, ...detail }, detail.evidence);
  // Readiness is read only once the description is here: before that, acceptance is unknown.
  const needs = detail ? lineNeeds(item, detail.description) : [];

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent
        className="gb-sheet fixed inset-y-0 right-0 left-auto top-0 flex h-full w-[440px] max-w-full translate-x-0 translate-y-0 flex-col rounded-none border-l border-line-hover bg-surface-3 p-0 shadow-[-24px_0_60px_rgba(0,0,0,0.4)]"
        aria-describedby={undefined}
      >
        {/* pr-12 clears the sheet's absolute close control (dialog.tsx, right-4 top-4). */}
        <div className="flex flex-none items-center justify-between gap-3 border-b border-line py-3.5 pl-5 pr-12">
          <DialogTitle className="font-mono text-small font-normal text-faint">{item.id}</DialogTitle>
          {canRecordMerge && (
            <Button type="button" variant="outline" size="sm" onClick={onRecordMerge}>
              Record merge
            </Button>
          )}
        </div>

        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-5">
          <div className="flex items-start gap-3">
            <StatusMenu status={item.status} onChange={onStatus} />
          </div>

          <h2 className="text-[17px] font-semibold leading-snug text-fg">{item.title}</h2>

          {/* Where the item belongs (GRPH-1744): a PRD, the maintenance line, or neither. */}
          <div className="flex flex-wrap items-center gap-2" data-testid="item-scope">
            {item.line_id ? (
              <span className="font-mono text-[12px] text-fg-2">Maintenance · {item.line_id}</span>
            ) : item.prd_id ? (
              <span className="font-mono text-small text-purple-2">
                Implements {item.prd_id}
                {item.prd_section ? ` · ${item.prd_section}` : ""}
              </span>
            ) : (
              <span className="font-mono text-[12px] text-[#e0b34a]">No PRD, no line</span>
            )}
            {item.severity === "security" && <SecurityChip />}
            {item.reporter?.name && (
              <span className="flex items-center gap-1.5 text-[12px] text-muted" data-testid="item-reporter">
                <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Reported by</span>
                <Avatar
                  initials={item.reporter.name.split(" ").map((p) => p[0]).slice(0, 2).join("")}
                  color={item.reporter.avatar ?? "#a78bfa"}
                  size={18}
                />
                <span className="text-fg-2">{item.reporter.name}</span>
                <span className="font-mono text-[10px] text-faint">@{item.reporter.handle}</span>
              </span>
            )}
          </div>

          {/* The type. "Not recorded" is a real value and is never guessed (GRPH-3485). */}
          <label className="flex items-center gap-2 text-body text-fg-2">
            Type
            <select
              data-testid="item-kind"
              className="rounded border border-control bg-transparent px-1 py-0.5"
              value={item.kind ?? ""}
              onChange={(e) => setKind(e.target.value as ItemKind)}
            >
              <option value="">Not recorded</option>
              <option value="feature">Feature</option>
              <option value="fix">Fix</option>
              <option value="performance">Performance</option>
              <option value="chore">Chore</option>
            </select>
          </label>
          {kindRefusal && (
            <p role="alert" data-testid="item-kind-refusal" className="text-small text-st-blocked">
              {kindRefusal}
            </p>
          )}

          {/* A fix's provenance; "not recorded" is a real value and always shows. */}
          {item.kind === "fix" && detail && (
            <div className={`text-body ${foundDuring ? "text-fg-2" : "text-muted-2"}`} data-testid="found-during">
              {foundDuring ? `Found during ${foundDuring}` : "Found during: not recorded"}
            </div>
          )}

          {item.filed_from && (
            <div className="text-body text-fg-2" data-testid="filed-from">
              {filedFromSentence(item.filed_from)}
            </div>
          )}

          {needs.length > 0 && (
            <div
              data-testid="sheet-needs"
              className="flex flex-col gap-1 rounded-[9px] border border-line-2 bg-surface-2 px-3 py-2.5"
            >
              {needs.map((n) => (
                <span key={n} className="text-body text-fg-2">
                  {n}
                </span>
              ))}
              <span className="mt-0.5 text-[12px] leading-normal text-muted">
                The line drain will not claim this until both exist.
              </span>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-1.5">
            {item.tags.map((t) => (
              <span
                key={t}
                className="rounded-md border border-line-2 bg-surface-2 px-2 py-0.5 font-mono text-[10px] text-muted"
              >
                {t}
              </span>
            ))}
            {item.effort > 0 && (
              <span className="rounded-md bg-surface-4 px-2 py-0.5 font-mono text-[10px] text-muted-2">
                {item.effort} pts
              </span>
            )}
          </div>

          {/* Fidelity (AL-68): high = needs a prototype before it can be specced in words. */}
          <div className="flex items-center gap-2">
            <FlaskConical size={13} className="text-faint" />
            <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Fidelity</span>
            <div className="flex items-center gap-1 rounded-lg border border-line-2 bg-surface-2 p-0.5">
              {(["low", "high"] as const).map((f) => (
                <button
                  key={f}
                  onClick={() => setFidelity(f)}
                  className={
                    "rounded-md px-2 py-0.5 font-mono text-[10.5px] transition-colors " +
                    (item.fidelity === f
                      ? f === "high"
                        ? "bg-[rgba(224,179,74,0.14)] text-[#e0b34a]"
                        : "bg-surface-4 text-fg"
                      : "text-muted hover:text-fg-2")
                  }
                >
                  {f}
                </button>
              ))}
            </div>
            {item.fidelity === "high" && (
              <span className="text-small text-[#e0b34a]">needs a prototype</span>
            )}
          </div>

          {/*
            Reach (GRPH-832): does this work change files, or a running system? `deploy` is
            refused to every spawned agent — delegation and the divvy both — so this control is
            the only way it gets set, and this page is the only place it can be. An agent's
            `update_item` refuses the field outright rather than ignoring it.
          */}
          <div className="flex items-center gap-2">
            <Radio size={13} className="text-faint" />
            <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Reach</span>
            <div className="flex items-center gap-1 rounded-lg border border-line-2 bg-surface-2 p-0.5">
              {(["repo", "deploy"] as const).map((r) => (
                <button
                  key={r}
                  onClick={() => setReach(r)}
                  className={
                    "rounded-md px-2 py-0.5 font-mono text-[10.5px] transition-colors " +
                    (item.reach === r
                      ? r === "deploy"
                        ? "bg-[rgba(255,107,107,0.14)] text-st-blocked"
                        : "bg-surface-4 text-fg"
                      : "text-muted hover:text-fg-2")
                  }
                >
                  {r}
                </button>
              ))}
            </div>
            {item.reach === "deploy" && (
              <span className="text-small text-st-blocked">no agent may take this</span>
            )}
          </div>

          {item.blocker && (
            <div className="rounded-[10px] border border-[rgba(255,107,107,0.25)] bg-[rgba(255,107,107,0.06)] px-3 py-2.5 text-body text-st-blocked">
              <span className="font-mono text-[10px] uppercase tracking-wide">Blocked · </span>
              {item.blocker}
            </div>
          )}

          {item.resolution && (
            <div
              data-testid="item-resolution"
              className="rounded-[10px] border border-line-2 bg-surface-2 px-3 py-2.5 text-body text-fg-2"
            >
              {item.resolution.kind === "moved" ? (
                <>
                  <span className="font-mono text-[10px] uppercase tracking-wide">Moved to </span>
                  <span className="font-mono">{item.resolution.to?.box_label}</span>
                  {" as "}
                  <span className="font-mono">{item.resolution.to?.item_id}</span>
                </>
              ) : (
                <>
                  <span className="font-mono text-[10px] uppercase tracking-wide">
                    {item.resolution.kind === "duplicate" ? "Duplicate of " : "Superseded by "}
                  </span>
                  <span className="font-mono">{item.resolution.of}</span>
                </>
              )}
              {item.resolution.reason ? ` · ${item.resolution.reason}` : ""}
              <span className="block text-small text-muted">
                Closed by {item.resolution.by}. Nothing was delivered here.
              </span>
            </div>
          )}

          {detail?.bounce_reason && (
            <div className="rounded-[10px] border border-[rgba(224,179,74,0.3)] bg-[rgba(224,179,74,0.07)] px-3 py-2.5 text-body text-[#e0b34a]">
              <span className="font-mono text-[10px] uppercase tracking-wide">Bounced · </span>
              {detail?.bounce_reason}
            </div>
          )}

          <Section label="Description" testId="item-description-section">
            {detail?.description ? (
              <div data-testid="item-description">
                <Markdown source={detail.description} />
              </div>
            ) : (
              <p className="text-[13px] leading-relaxed text-fg-2">{detail ? "No description." : "Loading…"}</p>
            )}
          </Section>

          {isBlock(detail?.description) && (
            <Section label="Pieces" testId="item-pieces">
              <BlockPieces itemId={item.id} />
            </Section>
          )}

          <Section label="Attempts" testId="item-attempt-instructions">
            <AttemptInstructions itemId={item.id} />
          </Section>

          {evidence.length > 0 && (
            <Section label="Proof of done">
              <div className="space-y-2">
                {evidence.map((e, i) => (
                  <div key={i} className="rounded-[10px] border border-[rgba(95,208,122,0.25)] bg-[rgba(95,208,122,0.05)] p-2.5">
                    <div className="mb-1 flex items-center gap-1.5">
                      <BadgeCheck size={12} className="text-st-done" />
                      <span className="font-mono text-[9px] uppercase tracking-wide text-st-done">{e.kind}</span>
                    </div>
                    {e.detail && <p className="text-[12px] leading-relaxed text-fg-2">{e.detail}</p>}
                    {e.url && (
                      <a
                        href={e.url}
                        target="_blank"
                        rel="noreferrer"
                        className="mt-1 inline-flex items-center gap-1 font-mono text-[10.5px] text-accent hover:underline"
                      >
                        <ExternalLink size={10} /> {e.url}
                      </a>
                    )}
                  </div>
                ))}
              </div>
            </Section>
          )}

          {(areaNames.length > 0 || item.area) && (
            <Section label="Area">
              <select
                aria-label="Area"
                value={item.area ?? ""}
                onChange={(e) => setArea(e.target.value)}
                className="h-8 rounded border border-border bg-transparent px-2 text-body"
              >
                <option value="">No area</option>
                {item.area && !areaNames.includes(item.area) && <option value={item.area}>{item.area}</option>}
                {areaNames.map((n) => (
                  <option key={n} value={n}>{n}</option>
                ))}
              </select>
            </Section>
          )}

          {(item.touchpoints?.length > 0 || item.claimed_by) && (
            <Section label="Code neighborhood">
              {item.claimed_by && (
                <div className="mb-2 flex items-center gap-1.5 font-mono text-small text-accent">
                  <span className="blink h-1.5 w-1.5 rounded-full bg-accent" />
                  claimed by {item.claimed_by}
                </div>
              )}
              {item.touchpoints?.length > 0 ? (
                <div className="flex flex-wrap gap-1.5">
                  {item.touchpoints.map((tp) => (
                    <span
                      key={tp}
                      className="rounded-md border border-line-2 bg-surface-2 px-1.5 py-0.5 font-mono text-[10.5px] text-muted-2"
                    >
                      {tp}
                    </span>
                  ))}
                </div>
              ) : (
                <p className="text-[12px] text-faint">No touchpoints declared.</p>
              )}
            </Section>
          )}

          <Section label="Linked code">
            <LinkedCode refId={item.id} projectId={activeId} />
          </Section>

          {(deps.length > 0 || dependents.length > 0) && (
            <Section label="Dependencies">
              {blockedBy.length > 0 && (
                <div className="mb-2 flex flex-wrap items-center gap-1.5 text-[12px] text-st-blocked">
                  <span className="font-mono text-[10px] uppercase tracking-wide">Blocked by ·</span>
                  {blockedBy.map((id, i) => (
                    <span key={`${id}-${i}`} className="rounded border border-[rgba(255,107,107,0.3)] px-1.5 py-px font-mono text-[10px]">
                      {id}
                    </span>
                  ))}
                </div>
              )}
              {deps.length > blockedBy.length && (
                <p className="mb-1.5 text-small text-faint">
                  Depends on {deps.length} item{deps.length > 1 ? "s" : ""} · {deps.length - blockedBy.length} done.
                </p>
              )}
              {dependents.length > 0 && (
                <p className="text-[12px] text-accent">
                  Unblocks {dependents.length} item{dependents.length > 1 ? "s" : ""} when done
                  {item.kind === "fix" ? ` · blocks ${dependents.join(", ")}` : ""}.
                </p>
              )}
            </Section>
          )}

          {item.pr && (
            <Section label="Pull request">
              <div className="rounded-[11px] border border-line-2 bg-surface-2 p-3">
                <div className="flex items-center gap-2">
                  <GitPullRequest size={14} style={{ color: PR_STATE_COLOR[item.pr.state] }} />
                  <span className="font-mono text-small" style={{ color: PR_STATE_COLOR[item.pr.state] }}>
                    #{item.pr.number}
                  </span>
                  <span className="truncate text-body text-fg-2">{item.pr.title}</span>
                </div>
                <div className="mt-2 flex items-center gap-3 font-mono text-[10.5px] text-faint">
                  <span className="text-st-done">+{item.pr.additions}</span>
                  <span className="text-st-blocked">−{item.pr.deletions}</span>
                  <span className="flex items-center gap-1">
                    <span className="h-1.5 w-1.5 rounded-full" style={{ background: CHECK_COLOR[item.pr.checks] }} />
                    {item.pr.checks}
                  </span>
                  <span className="ml-auto">{item.pr.ago}</span>
                </div>
              </div>
            </Section>
          )}

          <Section label={`Linked memory · ${linked.length}`}>
            {linked.length === 0 ? (
              <p className="text-body text-faint">No shards linked to this item.</p>
            ) : (
              <div className="space-y-2">
                {linked.map((s) => (
                  <div key={s.id} className="rounded-[10px] border border-line-2 bg-surface-2 p-2.5">
                    <div className="mb-1 font-mono text-[10px] text-faint">{s.source}</div>
                    <p className="text-[12px] leading-relaxed text-fg-2">{s.text}</p>
                  </div>
                ))}
              </div>
            )}
          </Section>

          {/* After what the item is and what it touches: the log is history (GRPH-2157). */}
          <TargetActivity projectId={activeId} targetType="item" targetId={item.id} collapseAfter={3} />

          <Section label="Assistant">
            <div className="h-[420px] min-w-0 overflow-hidden rounded-[11px] border border-line-2 bg-surface-2 p-2.5">
              <AssistantPanel entityType="item" entityId={item.id} projectId={item.project_id} entityTags={item.tags} />
            </div>
          </Section>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function Section({ label, children, testId }: { label: string; children: React.ReactNode; testId?: string }) {
  return (
    <div data-testid={testId}>
      <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">{label}</div>
      {children}
    </div>
  );
}
